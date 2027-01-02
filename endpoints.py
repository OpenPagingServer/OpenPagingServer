import base64
import contextlib
import hashlib
import hmac
import html
import http.client
import importlib.util
import ipaddress
import io
import itertools
import json
import math
import os
import random
import re
import select
import shutil
import socket
import subprocess
import struct
import sys
import tarfile
import tempfile
import threading
import time
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
import xml.etree.ElementTree as ET
import ast
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta as _timedelta
from pathlib import Path, PurePosixPath

try:
    import pymysql
except Exception:
    pymysql = None

try:
    from dotenv import load_dotenv
except Exception:
    def load_dotenv(*_args, **_kwargs):
        return False
from active_broadcast_store import (
    QUEUED_DELIVERY_PREFIX,
    RUNTIME_DIR,
    active_broadcast_stop_requested,
    clear_active_broadcast_stop_request,
    claim_active_broadcast_delivery,
    expire_active_broadcasts_by_template_ids,
    expire_active_broadcasts_triggered_by_template,
    fetch_active_broadcast,
    list_pending_active_broadcast_ids,
    mark_active_broadcast_delivery,
    put_active_broadcast,
    request_active_broadcast_stop,
    save_active_broadcast_recording,
    stage_broadcast_delivery_groups,
)
from group_features import (
    all_recipients_disabled,
    apply_all_recipients_policy,
    fetch_group_rows,
    recipient_group_ids,
    record_is_bell,
    record_is_immediate,
    regular_group_targets,
)
from srv import developer_log_message, developer_mode_enabled, developer_short_message
from srv import cap, cap_endpoint, cap_inbound, freepbx, save_to_file, web_widget
from srv.bell_feature import read_bells_enabled
from sip import night_ringer, night_ringer_schedule, wakeup, provisioning
from broadcasts import filter_message_markdown, public_message_values
from tts import available_tts_voices, decode_tts_token, encode_tts_token, iter_tts_ffmpeg_chunks, silence_duration, split_audio_entries
from multicastgatewayd import encode_local_source_packet
from sip import transparent, routes as sip_routes

INTERNAL_STREAMING_CODEC_SETTING = "internal_streaming_codec"
INTERNAL_STREAMING_CODEC_PCM = "pcm_s16le_48k_stereo"
INTERNAL_STREAMING_CODEC_PCMU = "pcmu_8k_mono"
INTERNAL_STREAMING_CODEC_DEFAULT = INTERNAL_STREAMING_CODEC_PCM
ENDPOINT_PCM_SAMPLE_RATE = 48000
ENDPOINT_PCM_CHANNELS = 2
ENDPOINT_PCM_SAMPLE_WIDTH = 2
ENDPOINT_PCM_FRAME_MS = 20
ENDPOINT_PCM_SAMPLES_PER_CHANNEL = 960
ENDPOINT_PCM_FRAME_BYTES = 3840
ENDPOINT_PCM_SILENCE_FRAME = b"\x00" * ENDPOINT_PCM_FRAME_BYTES

try:
    from sip.codec import (
        PCM_S16LE_CHANNELS as ENDPOINT_PCM_CHANNELS,
        PCM_S16LE_FRAME_BYTES as ENDPOINT_PCM_FRAME_BYTES,
        PCM_S16LE_FRAME_MS as ENDPOINT_PCM_FRAME_MS,
        PCM_S16LE_SAMPLE_RATE as ENDPOINT_PCM_SAMPLE_RATE,
        PCM_S16LE_SAMPLE_WIDTH as ENDPOINT_PCM_SAMPLE_WIDTH,
        PCM_S16LE_SAMPLES_PER_CHANNEL as ENDPOINT_PCM_SAMPLES_PER_CHANNEL,
        PCM_S16LE_SILENCE_FRAME as ENDPOINT_PCM_SILENCE_FRAME,
        SIP_CODEC_PAYLOADS as SIP_EDGE_CODEC_PAYLOADS,
        normalize_pcm_s16le_48k_stereo_frame as normalize_endpoint_pcm_frame,
        pcm_s16le_48k_stereo_to_ulaw as endpoint_pcm_to_ulaw,
        ulaw_to_pcm_s16le_48k_stereo as ulaw_to_endpoint_pcm,
        encode_pcm_s16le_48k_stereo_to_sip_rtp_payload as encode_edge_rtp_payload,
        decode_sip_rtp_payload_to_pcm_s16le_48k_stereo as decode_edge_rtp_payload,
    )
except ImportError:
    SIP_EDGE_CODEC_PAYLOADS = {
        "PCMU": {"payload_type": 0, "samples_per_frame": 160},
        "PCMA": {"payload_type": 8, "samples_per_frame": 160},
        "G722": {"payload_type": 9, "samples_per_frame": 160, "sample_rate_wire": 16000},
        "OPUS": {"payload_type": 111, "samples_per_frame": 960},
        "G7221C": {"payload_type": 121, "samples_per_frame": 640, "sample_rate_wire": 32000},
        "G726-32": {"payload_type": 2, "samples_per_frame": 160},
    }

    def normalize_endpoint_pcm_frame(payload, accept_legacy_ulaw=True):
        data = bytes(payload or b"")
        if accept_legacy_ulaw and len(data) <= 160:
            return ulaw_to_endpoint_pcm(data[:160].ljust(160, b"\xff"))
        return data[:ENDPOINT_PCM_FRAME_BYTES].ljust(ENDPOINT_PCM_FRAME_BYTES, b"\x00")

    def endpoint_pcm_to_ulaw(payload):
        data = normalize_endpoint_pcm_frame(payload, accept_legacy_ulaw=False)
        out = bytearray()
        for offset in range(0, len(data), 24):
            group = data[offset:offset + 24]
            values = struct.unpack("<12h", group)
            out.append(linear_to_ulaw(int(round(sum(values) / len(values)))))
        return bytes(out)

    def encode_edge_rtp_payload(codec_name, payload, encoder_state=None):
        frame = endpoint_pcm_to_ulaw(payload)
        if str(codec_name or "").upper() == "PCMA":
            return frame.translate(ULAW_TO_ALAW_TABLE), encoder_state
        return frame, encoder_state

    def decode_edge_rtp_payload(codec_name, payload, decoder_state=None):
        data = bytes(payload or b"")
        codec = str(codec_name or "").upper()
        if codec == "PCMA":
            return ulaw_to_endpoint_pcm(data.translate(ALAW_TO_ULAW_TABLE)), decoder_state
        if codec in ("", "PCMU"):
            return ulaw_to_endpoint_pcm(data), decoder_state
        return b"", decoder_state

try:
    from broadcasts import expand_message_variables, is_audio_type, message_expiration_is_immediate
except Exception:
    def expand_message_variables(text, _cursor, sender="", sender_context=None, now=None, api_cache=None, product_name=""):
        return str(text or "")
    def is_audio_type(value):
        return str(value or "").strip() in ("audio", "text+audio", "liveaudio", "liveaudio+text", "AudioMessage", "Text+AudioMessage", "Page")
    def message_expiration_is_immediate(value):
        return str(value or "").strip().lower() == "0m"

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

DB_HOST = os.getenv("DB_HOST")
DB_USER = os.getenv("DB_USER")
DB_PASS = os.getenv("DB_PASS")
DB_NAME = os.getenv("DB_NAME")
DEBUG = os.getenv("DEBUG", "").strip().lower() == "true"

def read_ops_version():
    pyproject_path = BASE_DIR / "pyproject.toml"
    try:
        text = pyproject_path.read_text(encoding="utf-8")
    except OSError:
        return "1.0.0"
    in_project_section = False
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            in_project_section = line == "[project]"
            continue
        if in_project_section:
            match = re.fullmatch(r"version\s*=\s*[\"']([^\"']+)[\"']", line)
            if match:
                return match.group(1)
    match = re.search(r"(?m)^\s*version\s*=\s*[\"']([^\"']+)[\"']", text)
    return match.group(1) if match else "1.0.0"


OPS_VERSION = read_ops_version()
MODULE_STORE_DIR = Path(os.getenv("ENDPOINT_MODULES_PATH", "/var/lib/openpagingserver/endpointmodules"))
DEVELOPER_MODULE_DIR = Path("/var/lib/openpagingserver/devepm")
MODULE_CACHE_DIR = Path(os.getenv("ENDPOINT_MODULE_CACHE_PATH", str(MODULE_STORE_DIR / ".cache")))
TRUSTED_CA_DIR = Path(os.getenv("OPS_TRUSTED_CA_DIR", "/etc/openpagingserver/trustedca"))
MODULE_LOG_DIR = Path(os.getenv("OPS_ENDPOINT_MODULE_LOG_DIR", "/var/log/openpagingserver/endpointmodules"))
ENDPOINT_IPC_SOCKET_PATH = Path(os.getenv("OPS_ENDPOINT_IPC_SOCKET_PATH", "/run/openpagingserver/endpointmodules.sock"))
LOG_FILE = MODULE_LOG_DIR / "endpoint_dispatch.log"
VALID_MESSAGE_PRIORITIES = {"Low", "Normal", "High", "Emergency"}
LIST_ENDPOINTS_STATUS_TIMEOUT = max(0.25, float(os.getenv("OPS_LIST_ENDPOINTS_STATUS_TIMEOUT", "1.5")))
MODULE_STATUS_CACHE_TTL = max(0.0, float(os.getenv("OPS_MODULE_STATUS_CACHE_TTL", "5")))
MODULE_STATUS_TASK_STALE_SECONDS = max(
    LIST_ENDPOINTS_STATUS_TIMEOUT,
    float(os.getenv("OPS_MODULE_STATUS_TASK_STALE_SECONDS", "30")),
)

loaded_modules = {}
module_load_errors = {}
loaded_modules_lock = threading.Lock()
module_status_lock = threading.Lock()
module_status_cache = {}
module_status_tasks = {}
module_sync_task_lock = threading.Lock()
module_sync_thread = None
module_sync_pending = False
endpoint_package_cache_lock = threading.Lock()
endpoint_package_info_cache = {}
endpoint_package_list_cache = {}
stream_states = {}
stream_states_lock = threading.Lock()
message_vendor_schema_ready = False
input_rate_limit_buckets = {}
input_rate_limit_lock = threading.Lock()
broadcast_watcher_stop = threading.Event()
broadcast_delivery_ids = set()
broadcast_delivery_lock = threading.Lock()
core = None
server_socket = None
thirdparty_warning_keys = set()
siptrunks_runtime = None
multicast_rtp_runtime = None
http_request_runtime = None
service_monitor_runtime = None
sound_card_runtime = None
cap_feed_poller = None
sound_card_input_frame_lock = threading.Lock()
sound_card_input_frames = {}
sound_card_capture_lock = threading.Lock()
sound_card_captures = {}
multicast_gateway_source_sock = None
multicast_gateway_source_lock = threading.Lock()
multicast_gateway_source_next_retry = 0.0
multicast_socket_sendto_patched = False


class StreamState:
    def __init__(self, stream_id, target_map):
        self.stream_id = stream_id
        self.target_map = target_map
        self.pending_modules = {name for name, targets in target_map.items() if targets}
        self.ready_modules = set()
        self.failed_modules = set()
        self.ready_event = threading.Event()
        self.ending = False

    def mark_ready(self, module_name):
        if module_name in self.pending_modules:
            self.ready_modules.add(module_name)
        if (self.ready_modules | self.failed_modules) >= self.pending_modules:
            self.ready_event.set()

    def mark_failed(self, module_name):
        if module_name in self.pending_modules:
            self.failed_modules.add(module_name)
        if (self.ready_modules | self.failed_modules) >= self.pending_modules:
            self.ready_event.set()


class RateLimitExceeded(RuntimeError):
    def __init__(self, retry_after):
        super().__init__(f"input module send rate limit exceeded; retry after {max(1, int(retry_after or 1))} seconds")
        self.retry_after = max(1, int(retry_after or 1))


def init(core_obj):
    global core, cap_feed_poller
    core = core_obj
    install_multicast_gateway_sendto_patch()
    try:
        ensure_siptrunks_schema()
    except Exception as exc:
        log(f"siptrunks schema init error: {exc}")
    try:
        ensure_multicast_rtp_schema()
    except Exception as exc:
        log(f"multicast rtp schema init error: {exc}")
    try:
        ensure_httprequest_schema()
    except Exception as exc:
        log(f"http request schema init error: {exc}")
    try:
        ensure_servicemonitor_schema()
    except Exception as exc:
        log(f"service monitor schema init error: {exc}")
    try:
        ensure_sound_card_schema()
    except Exception as exc:
        log(f"sound card schema init error: {exc}")
    ensure_builtin_modules_loaded()
    if cap_feed_poller is None:
        cap_feed_poller = cap_inbound.Poller(sip_query_all, sip_execute, get_dict_db_connection,
                                            ensure_message_vendor_schema, log)
        cap_feed_poller.start()
    schedule_module_sync()
    threading.Thread(target=start_ipc_server, daemon=True).start()
    threading.Thread(target=broadcast_watcher_loop, daemon=True).start()


def log(msg):
    msg = developer_log_message(msg)
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if DEBUG:
        try:
            LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(LOG_FILE, "a", encoding="utf-8") as handle:
                handle.write(f"[{timestamp}] {msg}\n")
        except OSError:
            print(msg)
    if core is not None and hasattr(core, "log"):
        core.log(msg)
    elif DEBUG:
        print(msg)


def page_debug(msg):
    if DEBUG:
        log(f"DEBUG {msg}")


def configured_thirdparty_user():
    return str(os.getenv("THIRDPARTY_USER", "") or "").strip()


def log_thirdparty_warning(key, msg):
    if key in thirdparty_warning_keys:
        return
    thirdparty_warning_keys.add(key)
    log(msg)


def safe_module_name(value):
    return re.fullmatch(r"^[A-Za-z0-9_-]+$", str(value or "")) is not None


def package_module_name(value):
    normalized = re.sub(r"[^A-Za-z0-9_-]+", "-", str(value or "").strip().lower()).strip("-_")
    return normalized or "module"


def supports_unix_sockets():
    return hasattr(socket, "AF_UNIX") and os.name != "nt"


def current_process_uid():
    geteuid = getattr(os, "geteuid", None)
    if geteuid is not None:
        return geteuid()
    getuid = getattr(os, "getuid", None)
    if getuid is not None:
        return getuid()
    return -1


def resolve_thirdparty_user_record(context="endpoint module"):
    user = configured_thirdparty_user()
    if not user:
        return None
    if os.name == "nt":
        log_thirdparty_warning(
            "thirdparty-windows",
            "THIRDPARTY_USER is set, but Windows process switching requires credentials; using the main OPS user",
        )
        return None
    try:
        import pwd
    except ImportError:
        log_thirdparty_warning(
            "thirdparty-pwd-unavailable",
            f"THIRDPARTY_USER={user!r} is set, but this platform cannot look up Unix users; using the main OPS user",
        )
        return None
    try:
        return pwd.getpwnam(user)
    except KeyError:
        log_thirdparty_warning(
            f"thirdparty-missing-{user}",
            f"THIRDPARTY_USER={user!r} was not found for {context}; using the main OPS user",
        )
        return None


def apply_endpoint_ipc_socket_permissions(sock_path):
    record = resolve_thirdparty_user_record("endpoint module IPC socket")
    if record is not None:
        try:
            uid = current_process_uid()
            os.chown(sock_path.parent, uid, record.pw_gid)
            os.chmod(sock_path.parent, 0o750)
            os.chown(sock_path, uid, record.pw_gid)
            os.chmod(sock_path, 0o660)
            log(f"endpoint IPC socket allows THIRDPARTY_USER={record.pw_name!r}")
            return
        except OSError as exc:
            log_thirdparty_warning(
                f"thirdparty-socket-perms-{record.pw_name}",
                f"Unable to grant THIRDPARTY_USER={record.pw_name!r} access to endpoint IPC socket: {exc}; using owner-only permissions",
            )
    try:
        os.chmod(sock_path, 0o600)
    except OSError as exc:
        log(f"unable to set endpoint IPC socket permissions: {exc}")


def tune_ipc_stream_socket(sock):
    try:
        family = getattr(sock, "family", None)
        if family in (socket.AF_INET, socket.AF_INET6):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    return sock


def connect_endpoint_ipc(timeout=2):
    if supports_unix_sockets() and ENDPOINT_IPC_SOCKET_PATH.exists():
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(str(ENDPOINT_IPC_SOCKET_PATH))
            return sock
        except Exception:
            sock.close()
            raise
    return tune_ipc_stream_socket(socket.create_connection(("127.0.0.1", 50000), timeout=timeout))


def create_endpoint_ipc_server_socket():
    if supports_unix_sockets():
        ENDPOINT_IPC_SOCKET_PATH.parent.mkdir(parents=True, exist_ok=True)
        try:
            if ENDPOINT_IPC_SOCKET_PATH.exists() or ENDPOINT_IPC_SOCKET_PATH.is_socket():
                ENDPOINT_IPC_SOCKET_PATH.unlink()
        except OSError:
            pass
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(ENDPOINT_IPC_SOCKET_PATH))
        apply_endpoint_ipc_socket_permissions(ENDPOINT_IPC_SOCKET_PATH)
        return sock, f"unix:{ENDPOINT_IPC_SOCKET_PATH}"
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 50000))
    return sock, "tcp:127.0.0.1:50000"


def clean_tar_name(name):
    clean = str(name or "").replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    return clean.lstrip("/")


def validate_tar_member(member):
    name = clean_tar_name(member.name)
    if not name:
        raise ValueError("tar member has an empty name")
    path = PurePosixPath(name)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise ValueError(f"unsafe tar member path: {member.name}")
    if member.issym() or member.islnk() or member.isdev():
        raise ValueError(f"unsupported tar member type: {member.name}")
    return name


def read_tar_file(tar, wanted_name):
    wanted_name = clean_tar_name(wanted_name)
    for member in tar.getmembers():
        name = validate_tar_member(member)
        if name == wanted_name and member.isfile():
            extracted = tar.extractfile(member)
            return extracted.read() if extracted is not None else b""
    return None


def safe_extract_tar_bytes(data, target_dir):
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    root = target_dir.resolve()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar.getmembers():
            name = validate_tar_member(member)
            destination = (root / name).resolve()
            if root not in destination.parents and destination != root:
                raise ValueError(f"unsafe tar extraction target: {name}")
            if member.isdir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            if source is None:
                continue
            with source, open(destination, "wb") as handle:
                shutil.copyfileobj(source, handle)


def bundle_regular_files(bundle_path):
    files = []
    with tarfile.open(bundle_path, "r:gz") as tar:
        for member in tar.getmembers():
            name = validate_tar_member(member)
            if not member.isfile() or name.startswith(".signature/"):
                continue
            extracted = tar.extractfile(member)
            files.append((name, extracted.read() if extracted is not None else b""))
    return files


def canonical_signature_payload(bundle_path):
    lines = [b"OPSEPM-SIGNATURE-V1\n"]
    for name, data in sorted(bundle_regular_files(bundle_path), key=lambda item: item[0]):
        digest = hashlib.sha256(data).hexdigest()
        lines.append(
            name.encode("utf-8")
            + b"\0"
            + str(len(data)).encode("ascii")
            + b"\0"
            + digest.encode("ascii")
            + b"\n"
        )
    return b"".join(lines)


def bundle_signature_digest(bundle_path):
    return hashlib.sha256(canonical_signature_payload(bundle_path)).digest()


def bundle_hash(bundle_path):
    digest = hashlib.sha256()
    with open(bundle_path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def module_type_tokens(value):
    normalized = re.sub(r"[^a-z]+", "", str(value or "").strip().lower())
    if normalized == "input":
        return {"input"}
    if normalized == "output":
        return {"output"}
    if normalized in {"inputoutput", "outputinput"}:
        return {"input", "output"}
    return set()


def normalize_module_type(value, default="Output"):
    raw = default if value in (None, "") else value
    tokens = module_type_tokens(raw)
    if tokens == {"input"}:
        return "Input"
    if tokens == {"output"}:
        return "Output"
    if tokens == {"input", "output"}:
        return "Input+Output"
    raise ValueError("manifest module type must be Input, Output, or Input+Output")


def module_type_has_input(value):
    return "input" in module_type_tokens(value)


def module_type_has_output(value):
    return "output" in module_type_tokens(value)


def read_manifest(bundle_path):
    with tarfile.open(bundle_path, "r:gz") as tar:
        raw = read_tar_file(tar, "manifest.json")
    if raw is None:
        raise ValueError("manifest.json is missing")
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        raise ValueError("manifest.json is empty")
    manifest = json.loads(text)
    if not isinstance(manifest, dict):
        raise ValueError("manifest.json must contain an object")
    module = package_module_name(manifest.get("module") or Path(bundle_path).stem)
    if not safe_module_name(module):
        raise ValueError("manifest module name is invalid")
    manifest["module"] = module
    manifest.setdefault("name", module)
    manifest.setdefault("version", "")
    manifest.setdefault("description", "")
    manifest.setdefault("developer", manifest.get("author", ""))
    declared_type = manifest.get("input_type") or manifest.get("type") or "Output"
    manifest["input_type"] = normalize_module_type(declared_type)
    manifest.setdefault("minimum_ops_version", OPS_VERSION)
    manifest.setdefault("requirements", [])
    return manifest


def load_crypto():
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec, ed25519, ed448, padding, rsa
    except Exception as exc:
        raise RuntimeError("cryptography is required for endpoint module signatures") from exc
    return {
        "x509": x509,
        "hashes": hashes,
        "ec": ec,
        "ed25519": ed25519,
        "ed448": ed448,
        "padding": padding,
        "rsa": rsa,
    }


def pem_blocks(data, marker=b"CERTIFICATE"):
    begin = b"-----BEGIN " + marker + b"-----"
    end = b"-----END " + marker + b"-----"
    blocks = []
    offset = 0
    while True:
        start = data.find(begin, offset)
        if start < 0:
            break
        finish = data.find(end, start)
        if finish < 0:
            break
        finish += len(end)
        blocks.append(data[start:finish] + b"\n")
        offset = finish
    return blocks


def load_pem_certs(data):
    crypto = load_crypto()
    return [crypto["x509"].load_pem_x509_certificate(block) for block in pem_blocks(data)]


def trusted_ca_certs():
    certs = []
    if not TRUSTED_CA_DIR.is_dir():
        return certs
    for path in sorted(TRUSTED_CA_DIR.iterdir()):
        if not path.is_file() or path.suffix.lower() not in {".pem", ".crt", ".cer"}:
            continue
        try:
            certs.extend(load_pem_certs(path.read_bytes()))
        except Exception:
            continue
    return certs


def cert_fingerprint(cert):
    crypto = load_crypto()
    return cert.fingerprint(crypto["hashes"].SHA256())


def cert_valid_now(cert):
    now = datetime.now(timezone.utc)
    not_before = getattr(cert, "not_valid_before_utc", None) or cert.not_valid_before.replace(tzinfo=timezone.utc)
    not_after = getattr(cert, "not_valid_after_utc", None) or cert.not_valid_after.replace(tzinfo=timezone.utc)
    return not_before <= now <= not_after


def cert_is_ca(cert):
    crypto = load_crypto()
    try:
        return bool(cert.extensions.get_extension_for_class(crypto["x509"].BasicConstraints).value.ca)
    except Exception:
        return True


def verify_cert_signature(child, issuer):
    crypto = load_crypto()
    public_key = issuer.public_key()
    signature_algorithm = child.signature_hash_algorithm
    if isinstance(public_key, crypto["rsa"].RSAPublicKey):
        public_key.verify(child.signature, child.tbs_certificate_bytes, crypto["padding"].PKCS1v15(), signature_algorithm)
    elif isinstance(public_key, crypto["ec"].EllipticCurvePublicKey):
        public_key.verify(child.signature, child.tbs_certificate_bytes, crypto["ec"].ECDSA(signature_algorithm))
    elif isinstance(public_key, (crypto["ed25519"].Ed25519PublicKey, crypto["ed448"].Ed448PublicKey)):
        public_key.verify(child.signature, child.tbs_certificate_bytes)
    else:
        public_key.verify(child.signature, child.tbs_certificate_bytes)


def certificate_chain_trusted(leaf, presented_certs, ca_certs):
    ca_certs = [cert for cert in ca_certs if cert_valid_now(cert)]
    if not ca_certs or not cert_valid_now(leaf):
        return False
    trusted_fingerprints = {cert_fingerprint(cert) for cert in ca_certs}
    if cert_fingerprint(leaf) in trusted_fingerprints:
        return True
    intermediates = [cert for cert in presented_certs[1:] if cert_valid_now(cert)]
    current = leaf
    seen = {cert_fingerprint(current)}
    for _ in range(len(intermediates) + len(ca_certs) + 1):
        issuer = None
        for candidate in intermediates + ca_certs:
            if current.issuer != candidate.subject or not cert_is_ca(candidate):
                continue
            try:
                verify_cert_signature(current, candidate)
                issuer = candidate
                break
            except Exception:
                continue
        if issuer is None:
            return False
        issuer_fingerprint = cert_fingerprint(issuer)
        if issuer_fingerprint in trusted_fingerprints:
            return True
        if issuer_fingerprint in seen:
            return False
        seen.add(issuer_fingerprint)
        current = issuer
    return False


def cert_subject_value(cert, attribute_name):
    crypto = load_crypto()
    oid = {
        "organization": crypto["x509"].NameOID.ORGANIZATION_NAME,
        "common_name": crypto["x509"].NameOID.COMMON_NAME,
    }[attribute_name]
    values = cert.subject.get_attributes_for_oid(oid)
    return values[0].value if values else ""


def certificate_organization(cert):
    return cert_subject_value(cert, "organization") or cert_subject_value(cert, "common_name") or "Unknown Organization"


def verify_payload_signature(leaf_cert, signature, digest):
    crypto = load_crypto()
    public_key = leaf_cert.public_key()
    if isinstance(public_key, crypto["rsa"].RSAPublicKey):
        public_key.verify(signature, digest, crypto["padding"].PKCS1v15(), crypto["hashes"].SHA256())
    elif isinstance(public_key, crypto["ec"].EllipticCurvePublicKey):
        public_key.verify(signature, digest, crypto["ec"].ECDSA(crypto["hashes"].SHA256()))
    elif isinstance(public_key, (crypto["ed25519"].Ed25519PublicKey, crypto["ed448"].Ed448PublicKey)):
        public_key.verify(signature, digest)
    else:
        public_key.verify(signature, digest)


def verify_bundle_signature(bundle_path):
    try:
        with tarfile.open(bundle_path, "r:gz") as tar:
            cert_pem = read_tar_file(tar, ".signature/cert.pem")
            signature = read_tar_file(tar, ".signature/signature.sig")
            legacy_cert_pem = read_tar_file(tar, "signature/cert.pem")
            legacy_signature = read_tar_file(tar, "signature/signature.sig")
        if not cert_pem or not signature:
            detail = ""
            if legacy_cert_pem or legacy_signature:
                detail = "found legacy signature/ folder; expected .signature/"
            return {"trusted": False, "signature_state": "unsigned", "error": "This module is unsigned and cannot be verified", "detail": detail}
        certs = load_pem_certs(cert_pem)
        if not certs:
            return {"trusted": False, "signature_state": "unsigned", "error": "This module is unsigned and cannot be verified"}
        leaf = certs[0]
        organization = certificate_organization(leaf)
        if not certificate_chain_trusted(leaf, certs, trusted_ca_certs()):
            return {
                "trusted": False,
                "signature_state": "untrusted",
                "error": "This module does not have a trusted CA. Refer to the developer for information.",
                "organization": organization,
            }
        verify_payload_signature(leaf, signature, bundle_signature_digest(bundle_path))
        return {
            "trusted": True,
            "signature_state": "trusted",
            "organization": organization,
            "signature_label": f"Signed by {organization}",
        }
    except Exception as exc:
        return {"trusted": False, "signature_state": "unsigned", "error": "This module is unsigned and cannot be verified", "detail": str(exc)}


def module_load_error_text(package):
    error = str(package.get("load_error") or "").strip()
    verification = package.get("verification") or {}
    if not error:
        error = str(verification.get("error") or "This module is unsigned and cannot be verified").strip()
    detail = str(verification.get("detail") or "").strip()
    if detail:
        return f"{error} ({detail})"
    return error


def extract_bundle_root_files(bundle_path, root_target):
    root_target = Path(root_target)
    root_target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(bundle_path, "r:gz") as tar:
        for member in tar.getmembers():
            name = validate_tar_member(member)
            if "/" in name or name in {"payload", "web"} or name.startswith(".signature/"):
                continue
            if not member.isfile():
                continue
            source = tar.extractfile(member)
            if source is None:
                continue
            with source, open(root_target / name, "wb") as handle:
                shutil.copyfileobj(source, handle)


def ensure_bundle_extracted(bundle_path, manifest=None):
    bundle_path = Path(bundle_path)
    manifest = manifest or read_manifest(bundle_path)
    module = manifest["module"]
    target = MODULE_CACHE_DIR / module / bundle_hash(bundle_path)
    marker = target / ".extracted"
    if marker.is_file():
        return {
            "cache_path": target,
            "payload_path": target / "payload",
            "web_path": target / "web",
            "root_path": target / "root",
        }
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix=".extract-", dir=str(target.parent)))
    try:
        with tarfile.open(bundle_path, "r:gz") as tar:
            payload_bytes = read_tar_file(tar, "payload")
            web_bytes = read_tar_file(tar, "web")
        if payload_bytes is None:
            raise ValueError("payload archive is missing")
        safe_extract_tar_bytes(payload_bytes, temp_dir / "payload")
        if web_bytes is not None:
            safe_extract_tar_bytes(web_bytes, temp_dir / "web")
        else:
            (temp_dir / "web").mkdir(parents=True, exist_ok=True)
        extract_bundle_root_files(bundle_path, temp_dir / "root")
        (temp_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
        install_sql = temp_dir / "root" / "install.sql"
        if install_sql.is_file() and not (temp_dir / "payload" / "install.sql").exists():
            shutil.copy2(install_sql, temp_dir / "payload" / "install.sql")
        if target.exists():
            shutil.rmtree(target)
        temp_dir.rename(target)
        (target / ".extracted").write_text("ok\n", encoding="utf-8")
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    return {
        "cache_path": target,
        "payload_path": target / "payload",
        "web_path": target / "web",
        "root_path": target / "root",
    }


def module_tables_from_install_sql(sql_text):
    tables = []
    for match in re.finditer(r"CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?\s+`?([^`\s(]+)`?", sql_text, re.IGNORECASE):
        table = match.group(1)
        if table.startswith("endpoints-") and table not in tables:
            tables.append(table)
    return tables


def endpoint_package_stat_key(bundle_path):
    stat = Path(bundle_path).stat()
    return (str(Path(bundle_path).resolve()), stat.st_size, getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000)))


def endpoint_package_directory_signature():
    if not MODULE_STORE_DIR.is_dir():
        return ()
    signature = []
    for path in sorted(MODULE_STORE_DIR.iterdir()):
        if not path.is_file() or path.suffix.lower() != ".opsepm":
            continue
        stat = path.stat()
        signature.append(
            (
                path.name,
                stat.st_size,
                getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000)),
            )
        )
    return tuple(signature)


def endpoint_package_info(bundle_path, extract_if_trusted=False):
    bundle_path = Path(bundle_path)
    cache_key = endpoint_package_stat_key(bundle_path)
    with endpoint_package_cache_lock:
        cached = endpoint_package_info_cache.get(cache_key)
        if cached is not None and (not extract_if_trusted or cached.get("extract_ready")):
            return dict(cached["info"])
    manifest = read_manifest(bundle_path)
    verification = verify_bundle_signature(bundle_path)
    info = {
        "module": manifest["module"],
        "bundle_path": bundle_path,
        "manifest": manifest,
        "verification": verification,
        "trusted": bool(verification.get("trusted")),
        "load_error": "" if verification.get("trusted") else "",
    }
    if not info["trusted"]:
        info["load_error"] = module_load_error_text(info)
    if extract_if_trusted and info["trusted"]:
        info.update(ensure_bundle_extracted(bundle_path, manifest))
    cache_entry = {
        "info": dict(info),
        "extract_ready": bool(info.get("trusted")) and "payload_path" in info and "web_path" in info,
    }
    with endpoint_package_cache_lock:
        endpoint_package_info_cache[cache_key] = cache_entry
    return dict(info)


def endpoint_package_files():
    if MODULE_STORE_DIR.is_dir():
        for path in sorted(MODULE_STORE_DIR.iterdir()):
            if path.suffix.lower() == ".opsepm" and path.is_file():
                yield path


def discover_endpoint_packages(extract_if_trusted=False):
    directory_signature = endpoint_package_directory_signature()
    cache_key = (extract_if_trusted, directory_signature)
    with endpoint_package_cache_lock:
        cached = endpoint_package_list_cache.get(cache_key)
        if cached is not None:
            return {name: dict(info) for name, info in cached.items()}
    modules = {}
    for path in endpoint_package_files():
        try:
            info = endpoint_package_info(path, extract_if_trusted=extract_if_trusted)
        except Exception as exc:
            module = package_module_name(path.stem)
            info = {
                "module": module,
                "bundle_path": path,
                "manifest": {
                    "module": module,
                    "name": module,
                    "description": "",
                    "version": "",
                    "developer": "",
                    "input_type": "Output",
                    "minimum_ops_version": OPS_VERSION,
                    "requirements": [],
                },
                "verification": {"trusted": False, "signature_state": "unsigned", "error": "This module is unsigned and cannot be verified", "detail": str(exc)},
                "trusted": False,
                "load_error": f"This module is unsigned and cannot be verified ({exc})",
            }
        name = info["module"]
        if info.get("trusted") or not modules.get(name, {}).get("trusted"):
            modules[name] = info
    cached_modules = {name: dict(info) for name, info in modules.items()}
    with endpoint_package_cache_lock:
        endpoint_package_list_cache[cache_key] = cached_modules
    return modules


def discover_endpoint_modules(extract_if_trusted=False):
    modules = discover_endpoint_packages(extract_if_trusted=extract_if_trusted)
    if not developer_mode_enabled() or not DEVELOPER_MODULE_DIR.is_dir():
        return modules

    reserved = {"siptrunks", "sipspeakers", "sipatas", "sipconsoles", "dialplan", freepbx.MODULE, MULTICAST_RTP_MODULE, HTTP_REQUEST_MODULE, SERVICE_MONITOR_MODULE, cap.MODULE, save_to_file.MODULE, web_widget.MODULE, night_ringer.MODULE}
    reserved.update(name.casefold() for name, info in modules.items() if info.get("trusted"))
    for folder in sorted(DEVELOPER_MODULE_DIR.iterdir()):
        name = folder.name
        if not safe_module_name(name) or name.casefold() in reserved:
            continue
        if not folder.is_dir() or folder.is_symlink():
            continue
        payload = folder / "payload" if (folder / "payload" / "index.py").is_file() else folder
        entry = payload / "index.py"
        if not entry.is_file():
            continue
        manifest = {}
        try:
            manifest_path = folder / "manifest.json"
            if manifest_path.is_file():
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if not isinstance(manifest, dict):
                    raise ValueError("manifest.json must contain an object")
            module_type = normalize_module_type(manifest.get("input_type") or manifest.get("type"))
        except (OSError, ValueError) as exc:
            log(f"Developer endpoint module {name}: {exc}")
            continue
        reserved.add(name.casefold())
        modules[name] = {
            "module": name,
            "bundle_path": folder,
            "payload_path": payload,
            "web_path": folder / "web" if (folder / "web").is_dir() else folder,
            "manifest": {"module": name, "name": name, "input_type": module_type},
            "verification": {"signature_state": "unpacked"},
            "can_load": True,
            "trusted": False,
        }
    return modules


def endpoint_module_can_load(info):
    return bool(info and (info.get("trusted") or info.get("can_load")))


def get_db_connection():
    if pymysql is None:
        raise RuntimeError("PyMySQL is not installed")
    return pymysql.connect(
        host=DB_HOST,
        user=DB_USER,
        password=DB_PASS,
        database=DB_NAME,
    )


SIP_TRUNK_TABLE = "sip-trunks"
SIP_DIALPLAN_TABLE = "endpoints-input-siptrunk"
SIP_OUTPUT_TABLE = "endpoints-output-siptrunk"
SIP_TRUNK_TYPE_IP = "IP"
SIP_TRUNK_TYPE_INBOUND_AUTH = "INBOUND_AUTH"
SIP_TRUNK_TYPE_OUTBOUND_AUTH = "OUTBOUND_AUTH"
SIP_OUTPUT_MODE_PAGE = "page"
SIP_OUTPUT_MODE_TELEPHONE = "telephone"
SIP_OUTPUT_MODE_SIMPLE = "simple"
SIP_SIMPLE_LABEL = "Outbound SIMPLE Instant Message"
SIP_SIMPLE_FIELDS = {
    "shortmessage": "Short Message",
    "longmessage": "Long Message",
    "name": "Broadcast Name",
    "image": "Image",
    "icon": "Icon",
    "color": "Color",
    "font": "Font",
    "priority": "Priority",
}
SIP_ANNOUNCEMENT_TIERS = (
    ("announcement_prompt", "Low / Normal", "preann.wav"),
    ("announcement_prompt_high", "High", "preann-high.wav"),
    ("announcement_prompt_emergency", "Emergency", "preann-emer.wav"),
)
SIP_ALERT_INFO_PRESETS = {
    "ring-answer": "ring-answer",
    "intercom": "intercom",
    "answer-after-0": "answer-after=0",
    "alert-autoanswer": "info=alert-autoanswer",
    "auto-answer": "auto answer",
    "intercom-true": "intercom=true",
}
SIP_OUTPUT_AMD_ACTIONS = {"hangup", "redial"}
SIP_OUTPUT_NAT_MODES = {"auto", "yes", "no"}
SIP_OUTPUT_FRAME_BYTES = ENDPOINT_PCM_FRAME_BYTES
SIP_OUTPUT_SILENCE_FRAME = ENDPOINT_PCM_SILENCE_FRAME
LIVE_AUDIO_MAX_BUFFER_FRAMES = 5
LIVE_AUDIO_TARGET_BUFFER_FRAMES = 2
SIP_AMD_FRAME_MS = 20
SIP_AMD_LISTEN_SECONDS = 4.5
SIP_AMD_TIMEOUT_STEP_MS = 250
SIP_AMD_MIN_VOICE_AVERAGE = 500.0
SIP_AMD_NOISE_MULTIPLIER = 2.5
SIP_AMD_MACHINE_CONTINUOUS_MS = 1800
SIP_AMD_MACHINE_TOTAL_MS = 2400
SIP_AMD_MACHINE_AFTER_PAUSE_MS = 1400
SIP_AMD_HUMAN_MIN_GREETING_MS = 200
SIP_AMD_HUMAN_MAX_GREETING_MS = 1200
SIP_AMD_HUMAN_TOTAL_MS = 1400
SIP_AMD_HUMAN_PAUSE_MS = 700
SIP_AMD_BEEP_FREQUENCIES = (900, 1000, 1100, 1400)
SIP_AMD_BEEP_POWER_RATIO = 18.0
SIP_AMD_BEEP_MIN_ENERGY = 700.0
SIP_AMD_BEEP_MS = 100
MULTICAST_RTP_MODULE = "multicastrtp"
MULTICAST_RTP_TABLE = "endpoints-output-multicastrtp"
MULTICAST_RTP_NAME = "Multicast RTP"
MULTICAST_RTP_ALLOW_ODD_PORTS_SETTING = "multicast_rtp_allow_odd_ports"
MULTICAST_RTP_DESCRIPTION = "Send multicast audio to IP phones and speakers or receive audio from another server or device"
MULTICAST_RTP_WARNING = "Open Paging Server is unable to guarantee the delivery of audio to endpoints. Ensure that every single device subscribed to a multicast stream is able to reliably receive audio before beginning production use. Multicast packets are not transmitted over WAN and most VPN tunnels. In such a case you will need a multicast gateway."
MULTICAST_RTP_COMPRESSED_CODECS = {
    "PCMU": 0,
    "PCMA": 8,
    "G722": 9,
    "OPUS": 111,
    "G7221C": 121,
    "G726-32": 96,
}
MULTICAST_RTP_PCM_FORMATS = {
    "S16LE48": {"payload_type": 96, "label": "PCM S16LE Stereo 48 kHz", "sample_rate": 48000, "sample_format": "s16le", "sample_width": 2, "channels": 2},
    "S16LE1M": {"payload_type": 96, "label": "PCM S16LE Mono 48 kHz", "sample_rate": 48000, "sample_format": "s16le", "sample_width": 2, "channels": 1},
    "L16-8K": {"payload_type": 96, "label": "16-bit Linear PCM (L16) Stereo 8 kHz", "sample_rate": 8000, "sample_format": "s16be", "sample_width": 2, "channels": 2},
    "L16-8M": {"payload_type": 96, "label": "16-bit Linear PCM (L16) Mono 8 kHz", "sample_rate": 8000, "sample_format": "s16be", "sample_width": 2, "channels": 1},
    "L16-16K": {"payload_type": 96, "label": "16-bit Linear PCM (L16) Stereo 16 kHz", "sample_rate": 16000, "sample_format": "s16be", "sample_width": 2, "channels": 2},
    "L16-16M": {"payload_type": 96, "label": "16-bit Linear PCM (L16) Mono 16 kHz", "sample_rate": 16000, "sample_format": "s16be", "sample_width": 2, "channels": 1},
    "L16-32K": {"payload_type": 96, "label": "16-bit Linear PCM (L16) Stereo 32 kHz", "sample_rate": 32000, "sample_format": "s16be", "sample_width": 2, "channels": 2},
    "L16-32M": {"payload_type": 96, "label": "16-bit Linear PCM (L16) Mono 32 kHz", "sample_rate": 32000, "sample_format": "s16be", "sample_width": 2, "channels": 1},
    "L16-441": {"payload_type": 10, "label": "16-bit Linear PCM (L16) Stereo 44.1 kHz", "sample_rate": 44100, "sample_format": "s16be", "sample_width": 2, "channels": 2},
    "L16-44M": {"payload_type": 11, "label": "16-bit Linear PCM (L16) Mono 44.1 kHz", "sample_rate": 44100, "sample_format": "s16be", "sample_width": 2, "channels": 1},
    "L16-48K": {"payload_type": 96, "label": "16-bit Linear PCM (L16) Stereo 48 kHz", "sample_rate": 48000, "sample_format": "s16be", "sample_width": 2, "channels": 2},
    "L16-48M": {"payload_type": 96, "label": "16-bit Linear PCM (L16) Mono 48 kHz", "sample_rate": 48000, "sample_format": "s16be", "sample_width": 2, "channels": 1},
    "L16-96K": {"payload_type": 96, "label": "16-bit Linear PCM (L16) Stereo 96 kHz", "sample_rate": 96000, "sample_format": "s16be", "sample_width": 2, "channels": 2},
    "L16-96M": {"payload_type": 96, "label": "16-bit Linear PCM (L16) Mono 96 kHz", "sample_rate": 96000, "sample_format": "s16be", "sample_width": 2, "channels": 1},
    "PCM-U8": {"payload_type": 96, "label": "8-bit unsigned PCM (L8) Stereo 48 kHz", "sample_rate": 48000, "sample_format": "u8", "sample_width": 1, "channels": 2},
    "PCM-U8M": {"payload_type": 96, "label": "8-bit unsigned PCM (L8) Mono 48 kHz", "sample_rate": 48000, "sample_format": "u8", "sample_width": 1, "channels": 1},
    "PCM-S16": {"payload_type": 96, "label": "16-bit signed PCM (S16BE) Stereo 48 kHz", "sample_rate": 48000, "sample_format": "s16be", "sample_width": 2, "channels": 2},
    "PCM-S16M": {"payload_type": 96, "label": "16-bit signed PCM (S16BE) Mono 48 kHz", "sample_rate": 48000, "sample_format": "s16be", "sample_width": 2, "channels": 1},
    "PCM-S24": {"payload_type": 96, "label": "24-bit signed PCM (L24/S24BE) Stereo 48 kHz", "sample_rate": 48000, "sample_format": "s24be", "sample_width": 3, "channels": 2},
    "PCM-S24M": {"payload_type": 96, "label": "24-bit signed PCM (L24/S24BE) Mono 48 kHz", "sample_rate": 48000, "sample_format": "s24be", "sample_width": 3, "channels": 1},
    "PCM-S32": {"payload_type": 96, "label": "32-bit signed PCM (S32BE) Stereo 48 kHz", "sample_rate": 48000, "sample_format": "s32be", "sample_width": 4, "channels": 2},
    "PCM-S32M": {"payload_type": 96, "label": "32-bit signed PCM (S32BE) Mono 48 kHz", "sample_rate": 48000, "sample_format": "s32be", "sample_width": 4, "channels": 1},
    "PCM-F32": {"payload_type": 96, "label": "32-bit float PCM (F32BE) Stereo 48 kHz", "sample_rate": 48000, "sample_format": "f32be", "sample_width": 4, "channels": 2},
    "PCM-F32M": {"payload_type": 96, "label": "32-bit float PCM (F32BE) Mono 48 kHz", "sample_rate": 48000, "sample_format": "f32be", "sample_width": 4, "channels": 1},
    "PCM-F64": {"payload_type": 96, "label": "64-bit float PCM (F64BE) Stereo 48 kHz", "sample_rate": 48000, "sample_format": "f64be", "sample_width": 8, "channels": 2},
    "PCM-F64M": {"payload_type": 96, "label": "64-bit float PCM (F64BE) Mono 48 kHz", "sample_rate": 48000, "sample_format": "f64be", "sample_width": 8, "channels": 1},
}
MULTICAST_RTP_CODEC_OPTIONS = (
    ("PCMU", "PCMU"),
    ("PCMA", "PCMA"),
    ("G722", "G722"),
    ("G7221C", "G7221C"),
    ("G726-32", "G726-32"),
    ("OPUS", "OPUS"),
    *((codec, info["label"]) for codec, info in MULTICAST_RTP_PCM_FORMATS.items()),
)
MULTICAST_RTP_CODECS = {
    **MULTICAST_RTP_COMPRESSED_CODECS,
    **{codec: info["payload_type"] for codec, info in MULTICAST_RTP_PCM_FORMATS.items()},
}
MULTICAST_RTP_STATIC_PAYLOAD_TYPES = {
    "PCMU": 0,
    "PCMA": 8,
    "G722": 9,
    "L16-441": 10,
    "L16-44M": 11,
}
MULTICAST_RTP_DEFAULT_PACKET_MS = 20
MULTICAST_RTP_MIN_PACKET_MS = 20
MULTICAST_RTP_MAX_PACKET_MS = 200
MULTICAST_RTP_FRAME_MS = 20
MULTICAST_RTP_FRAME_SIZE = ENDPOINT_PCM_FRAME_BYTES
MULTICAST_RTP_TARGET_MEDIA_BYTES = 1200
MULTICAST_RTP_CODEC_RESTART_SECONDS = 5.0
try:
    MULTICAST_RTP_READY_SILENCE_FRAMES = max(1, int(os.getenv("OPS_MULTICAST_PREROLL_FRAMES", "3")))
except (TypeError, ValueError):
    MULTICAST_RTP_READY_SILENCE_FRAMES = 3
MULTICAST_RTP_IDLE_SECONDS = 1.0
MULTICAST_RTP_STANDBY_MODES = ("stop", "rebroadcast", "silence")
MULTICAST_RTP_STANDBY_MSG_ACTIONS = ("keep", "stop", "silence", "emergency")
MULTICAST_RTP_MAX_STANDBY_SOURCES = 250
MULTICAST_RTP_STANDBY_SOURCE_PLACEHOLDER = (
    "ex: https://radio.example.com/stream.mp3, rtp://239.255.0.1:2000, rtp://10.0.0.10:5004"
)
MULTICAST_RTP_AMP_MIN_DB = -40
MULTICAST_RTP_AMP_MAX_DB = 20
MULTICAST_RTP_AMP_DEFAULTS = {
    "amp_master": "0",
    "amp_page": "-10",
    "amp_bell": "0",
    "amp_message": "mute",
}
MULTICAST_RTP_LINEIN_AMP_DEFAULT = "-10"
MESSAGE_PRIORITY_ORDER = {"Low": 0, "Normal": 1, "High": 2, "Emergency": 3}
MULTICAST_GATEWAY_HOST = os.getenv("OPS_MULTICAST_GATEWAY_HOST", "127.0.0.1")
MULTICAST_GATEWAY_PORT = int(os.getenv("OPS_MULTICAST_GATEWAY_PORT", "8710"))
HTTP_REQUEST_MODULE = "httprequest"
HTTP_REQUEST_TABLE = "endpoints-output-httprequest"
HTTP_REQUEST_TEMPLATE_TABLE = "endpoints-output-httprequest-templates"
HTTP_REQUEST_NAME = "HTTP Request"
HTTP_REQUEST_DESCRIPTION = "Send broadcasts and control multicast audio via HTTP requests"
HTTP_REQUEST_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD")
HTTP_REQUEST_AUTH_TYPES = {"none", "basic", "digest", "apikey"}
HTTP_REQUEST_DEFAULT_TIMEOUT = 30
HTTP_REQUEST_STATUS_MODES = {"disabled": "Disabled", "ping": "Ping Host", "options": "OPTIONS Check"}
HTTP_REQUEST_MULTICAST_PORT_RANGE = (20000, 49999)
HTTP_REQUEST_MULTICAST_DELAY_MS = 80
HTTP_REQUEST_MULTICAST_MAX_DELAY_MS = 5000
HTTP_REQUEST_MULTICAST_RANGE = ("224.0.0.0", "239.255.255.255")
HTTP_REQUEST_SIMULTANEOUS_MODES = {
    "allow": "Allow starting simultaneous broadcasts if needed",
    "mix": "Always mix audio (may cause broadcasts to be heard by unintended groups)",
    "deny": "Do not allow simultaneous broadcasts",
}
HTTP_REQUEST_MULTICAST_RE = re.compile(r"\$\{multicast(ip|address|port)\}", re.IGNORECASE)
HTTP_REQUEST_MEDIA_RE = re.compile(r"\$\{(hasaudio|hasvisual|isaudible|isvisual)\}", re.IGNORECASE)
HTTP_REQUEST_MEDIA_SECTION_RE = re.compile(
    r"\$\{(?:if:(!?(?:hasaudio|hasvisual|isaudible|isvisual))|(endif))\}", re.IGNORECASE
)
HTTP_REQUEST_VARIABLE_RE = re.compile(r"\$\{(shortmessage|longmessage|color|fontname)(?::([^}]+))?\}", re.IGNORECASE)
HTTP_REQUEST_MESSAGE_VARIABLE_RE = re.compile(r"\$\{vs:([^{}]*)\}", re.IGNORECASE)
SERVICE_MONITOR_MODULE = "servicemonitor"
SERVICE_MONITOR_TABLE = "endpoints-input-servicemonitor"
SERVICE_MONITOR_NAME = "Service Monitor"
SERVICE_MONITOR_DESCRIPTION = "Get notified when a service goes down"
SOUND_CARD_MODULE = "soundcard"
SOUND_CARD_TABLE = "endpoints-output-soundcard"
SOUND_CARD_NAME = "Sound card"
SOUND_CARD_DESCRIPTION = "Send and receive audio through local sound cards on this server"
SERVICE_MONITOR_TYPES = ("ping", "tcp", "http", "sip", "uptimekuma")
SERVICE_MONITOR_TYPE_LABELS = {
    "ping": "Ping",
    "tcp": "TCP Port",
    "http": "HTTP(s)",
    "sip": "SIP OPTIONS",
    "uptimekuma": "Uptime Kuma",
}
SERVICE_MONITOR_DEFAULT_INTERVAL = 60
SERVICE_MONITOR_MIN_INTERVAL = 5
SERVICE_MONITOR_MAX_INTERVAL = 86400
SERVICE_MONITOR_DEFAULT_RETRIES = 5
SERVICE_MONITOR_MIN_RETRIES = 0
SERVICE_MONITOR_MAX_RETRIES = 4096
SERVICE_MONITOR_STARTUP_GRACE_SECONDS = 15
SERVICE_MONITOR_DEFAULT_WAIT_FOR_UP = 0
SERVICE_MONITOR_MIN_WAIT_FOR_UP = 0
SERVICE_MONITOR_MAX_WAIT_FOR_UP = 86400
SERVICE_MONITOR_DOWN_DEFAULTS_AUDIO = "OPS-ShortBlip10Second-400Tria.wav"
SERVICE_MONITOR_DOWN_AUDIO_CANDIDATES = (
    "OPS-ShortBlip10Second-400Tria.wav",
    "OPS-400HZ-MedPulse.wav",
)
SERVICE_MONITOR_UP_AUDIO_CANDIDATES = (
    "OPS-DualChime.wav",
    "OPS-900HZ-SlowPulse.wav",
)
SERVICE_MONITOR_HTTP_FAIL_TOKENS = ("noresponse", "4xx", "5xx")
SERVICE_MONITOR_HTTP_DEFAULT_FAIL = ["noresponse", "4xx", "5xx"]
SERVICE_MONITOR_HTTP_CODE_CHOICES = (
    400, 401, 403, 404, 405, 408, 409, 410, 429,
    500, 501, 502, 503, 504, 505,
)


def linear_to_alaw(sample):
    sample = int(sample)
    if sample >= 0:
        mask = 0xD5
    else:
        mask = 0x55
        sample = -sample - 8
    if sample < 0:
        sample = 0
    if sample > 32635:
        sample = 32635
    if sample >= 256:
        exponent = 7
        exp_mask = 0x4000
        while exponent > 0 and not (sample & exp_mask):
            exponent -= 1
            exp_mask >>= 1
        value = (exponent << 4) | ((sample >> (exponent + 3)) & 0x0F)
    else:
        value = sample >> 4
    return value ^ mask


def build_ulaw_to_alaw_table():
    values = []
    for index in range(256):
        ulaw = (~index) & 0xFF
        sign = ulaw & 0x80
        exponent = (ulaw >> 4) & 0x07
        mantissa = ulaw & 0x0F
        sample = (mantissa << 3) + 0x84
        sample <<= exponent
        sample -= 0x84
        if sign:
            sample = -sample
        values.append(linear_to_alaw(sample))
    return bytes(values)


ULAW_TO_ALAW_TABLE = build_ulaw_to_alaw_table()
ULAW_FRAME_BYTES = 160
ULAW_SILENCE_FRAME = b"\xff" * ULAW_FRAME_BYTES
MULTICAST_RTP_SILENCE_FRAME = ENDPOINT_PCM_SILENCE_FRAME


def normalize_internal_streaming_codec(value):
    token = str(value or "").strip().lower()
    if token in {
        INTERNAL_STREAMING_CODEC_PCMU,
        "pcmu",
        "mulaw",
        "ulaw",
        "g711u",
        "legacy",
    }:
        return INTERNAL_STREAMING_CODEC_PCMU
    return INTERNAL_STREAMING_CODEC_PCM


def configured_internal_streaming_codec():
    """Read the format used between audio producers and endpoint modules.

    Missing/unavailable settings deliberately resolve to PCM so upgrades and
    installations created before this setting keep the recommended default.
    The value is read once when each stream is prepared, allowing a settings
    change to affect new streams without interrupting audio already in flight.
    """
    try:
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT value FROM systemsettings WHERE parameter=%s LIMIT 1",
                    (INTERNAL_STREAMING_CODEC_SETTING,),
                )
                row = cur.fetchone()
        finally:
            conn.close()
    except Exception:
        row = None
    value = row[0] if row else INTERNAL_STREAMING_CODEC_DEFAULT
    return normalize_internal_streaming_codec(value)


def internal_streaming_uses_pcm(codec=None):
    selected = configured_internal_streaming_codec() if codec is None else codec
    return normalize_internal_streaming_codec(selected) == INTERNAL_STREAMING_CODEC_PCM


def internal_stream_audio_metadata(codec):
    """Describe the exact audio frames delivered to endpoint modules.

    The IPC prepare command is the authoritative producer contract for a
    stream.  Passing the same contract to ``handle_dispatch`` prevents an
    endpoint module from having to infer PCM versus legacy PCMU from the first
    chunk it happens to receive.
    """
    normalized = normalize_internal_streaming_codec(codec)
    if normalized == INTERNAL_STREAMING_CODEC_PCM:
        return {
            "internal_streaming_codec": normalized,
            "audio_codec": normalized,
            "audio_sample_rate": ENDPOINT_PCM_SAMPLE_RATE,
            "audio_channels": ENDPOINT_PCM_CHANNELS,
            "audio_sample_width": ENDPOINT_PCM_SAMPLE_WIDTH,
            "audio_frame_ms": ENDPOINT_PCM_FRAME_MS,
            "audio_frame_bytes": ENDPOINT_PCM_FRAME_BYTES,
        }
    return {
        "internal_streaming_codec": normalized,
        "audio_codec": normalized,
        "audio_sample_rate": 8000,
        "audio_channels": 1,
        "audio_sample_width": 1,
        "audio_frame_ms": ENDPOINT_PCM_FRAME_MS,
        "audio_frame_bytes": ULAW_FRAME_BYTES,
    }


def build_ulaw_to_linear_table():
    values = []
    for index in range(256):
        ulaw = (~index) & 0xFF
        sign = ulaw & 0x80
        exponent = (ulaw >> 4) & 0x07
        mantissa = ulaw & 0x0F
        sample = (mantissa << 3) + 0x84
        sample <<= exponent
        sample -= 0x84
        values.append(-sample if sign else sample)
    return values


ULAW_TO_LINEAR_TABLE = build_ulaw_to_linear_table()


def linear_to_ulaw(sample):
    return LINEAR_TO_ULAW_TABLE[int(sample) & 0xFFFF]


def _build_linear_to_ulaw_table():
    values = []
    for index in range(65536):
        sample = index
        if sample > 32767:
            sample -= 65536
        bias = 0x84
        clip = 32635
        sign = 0
        if sample < 0:
            sample = -sample
            sign = 0x80
        if sample > clip:
            sample = clip
        sample += bias
        exponent = 7
        exp_mask = 0x4000
        while exponent > 0 and not (sample & exp_mask):
            exponent -= 1
            exp_mask >>= 1
        mantissa = (sample >> (exponent + 3)) & 0x0F
        values.append((~(sign | (exponent << 4) | mantissa)) & 0xFF)
    return tuple(values)


LINEAR_TO_ULAW_TABLE = _build_linear_to_ulaw_table()


def _build_alaw_to_ulaw_table():
    values = []
    for index in range(256):
        alaw = index ^ 0x55
        sign = alaw & 0x80
        exponent = (alaw >> 4) & 0x07
        mantissa = alaw & 0x0F
        sample = (mantissa << 4) + 8
        if exponent > 0:
            sample += 0x100
            sample <<= (exponent - 1)
        if not sign:
            sample = -sample
        values.append(linear_to_ulaw(sample))
    return bytes(values)


ALAW_TO_ULAW_TABLE = _build_alaw_to_ulaw_table()

ULAW_TO_PCM16LE_TABLE = tuple(
    struct.pack("<h", int(sample)) for sample in ULAW_TO_LINEAR_TABLE
)


if "ulaw_to_endpoint_pcm" not in globals():
    def ulaw_to_endpoint_pcm(payload):
        out = bytearray()
        for value in bytes(payload or b""):
            sample = ULAW_TO_PCM16LE_TABLE[value]
            out.extend((sample + sample) * 6)
        return bytes(out)


def mix_ulaw_frames(frames):
    if not frames:
        return ULAW_SILENCE_FRAME
    if len(frames) == 1:
        return frames[0]
    mixed = bytearray(ULAW_FRAME_BYTES)
    for index in range(ULAW_FRAME_BYTES):
        total = 0
        for frame in frames:
            total += ULAW_TO_LINEAR_TABLE[frame[index]]
        if total > 32767:
            total = 32767
        elif total < -32768:
            total = -32768
        mixed[index] = LINEAR_TO_ULAW_TABLE[total & 0xFFFF]
    return bytes(mixed)


def mix_endpoint_pcm_frames(frames):
    """Mix canonical S16LE stereo frames with saturating 16-bit addition."""
    if not frames:
        return ENDPOINT_PCM_SILENCE_FRAME
    if len(frames) == 1:
        return normalize_endpoint_pcm_frame(frames[0], accept_legacy_ulaw=False)
    normalized = [normalize_endpoint_pcm_frame(frame, accept_legacy_ulaw=False) for frame in frames]
    sample_sets = [struct.unpack("<1920h", frame) for frame in normalized]
    mixed = bytearray(ENDPOINT_PCM_FRAME_BYTES)
    for index, values in enumerate(zip(*sample_sets)):
        sample = max(-32768, min(32767, sum(values)))
        struct.pack_into("<h", mixed, index * 2, sample)
    return bytes(mixed)


def mix_endpoint_pcm_background_with_foreground(background_frame, foreground_frame):
    background = normalize_endpoint_pcm_frame(background_frame, accept_legacy_ulaw=False)
    foreground = normalize_endpoint_pcm_frame(foreground_frame, accept_legacy_ulaw=False)
    mixed = bytearray(ENDPOINT_PCM_FRAME_BYTES)
    for index, (background_sample, foreground_sample) in enumerate(
        zip(struct.unpack("<1920h", background), struct.unpack("<1920h", foreground))
    ):
        background_min = -32768 - foreground_sample
        background_max = 32767 - foreground_sample
        background_sample = max(background_min, min(background_max, background_sample))
        struct.pack_into("<h", mixed, index * 2, foreground_sample + background_sample)
    return bytes(mixed)


def endpoint_module_audio_frame(module_name, audio_frame, internal_codec=None):
    """Normalize a delivery to the configured endpoint-module contract.

    Both source formats remain accepted at this boundary. New streams use
    stereo S16LE at 48 kHz by default; legacy mode emits 8 kHz mono PCMU.
    """
    data = bytes(audio_frame or b"")
    if internal_streaming_uses_pcm(internal_codec):
        if len(data) == ENDPOINT_PCM_FRAME_BYTES:
            return data
        return ulaw_to_endpoint_pcm(data[:ULAW_FRAME_BYTES].ljust(ULAW_FRAME_BYTES, b"\xff"))
    if len(data) == ENDPOINT_PCM_FRAME_BYTES:
        return endpoint_pcm_to_ulaw(data)
    return data[:ULAW_FRAME_BYTES].ljust(ULAW_FRAME_BYTES, b"\xff")


def coerce_endpoint_pcm_audio(chunk):
    """Accept native PCM and the former 160-byte PCMU input for compatibility."""
    data = bytes(chunk or b"")
    if not data:
        return b""
    if len(data) % ENDPOINT_PCM_FRAME_BYTES == 0:
        return data
    converted = bytearray()
    for offset in range(0, len(data), ULAW_FRAME_BYTES):
        frame = data[offset:offset + ULAW_FRAME_BYTES]
        if len(frame) < ULAW_FRAME_BYTES:
            frame = frame.ljust(ULAW_FRAME_BYTES, b"\xff")
        converted.extend(ulaw_to_endpoint_pcm(frame))
    return bytes(converted)


def multicast_priority_value(metadata):
    if not isinstance(metadata, dict):
        return "Normal"
    priority = str(metadata.get("priority") or "Normal").strip().title()
    return priority if priority in VALID_MESSAGE_PRIORITIES else "Normal"


def multicast_broadcast_class(action, metadata, broadcast_id=None):
    """Classify a dispatch as 'page', 'linein', 'bell' or 'message' so standby background
    ducking can pick the matching amplify setting."""
    if action == "prepare_livepage":
        return "linein" if multicast_broadcast_is_linein(action, metadata, broadcast_id) else "page"
    meta = dict(metadata) if isinstance(metadata, dict) else {}
    record = None
    if broadcast_id:
        try:
            record = fetch_active_broadcast(str(broadcast_id).strip())
        except Exception:
            record = None
    if isinstance(record, dict):
        meta = {**record, **meta}
        runtime_kind = str(record.get("runtime_kind") or "").strip().lower()
        if runtime_kind in {"linein", "multicast_linein"}:
            return "linein"
        if runtime_kind == "livepage":
            return "page"
        if record_is_bell(record):
            return "bell"
    msg_type = str(meta.get("type") or "").strip().lower()
    if msg_type in ("page", "liveaudio"):
        return "page"
    sender = str(meta.get("sender") or "").strip().lower()
    template_id = str(meta.get("template_id") or "").strip().lower()
    if sender == "belld" or template_id.startswith("bell-"):
        return "bell"
    return "message"


def multicast_broadcast_is_linein(action, metadata, broadcast_id=None):
    if action != "prepare_livepage":
        return False
    meta = dict(metadata) if isinstance(metadata, dict) else {}
    runtime_kind = str(meta.get("runtime_kind") or "").strip().lower()
    if runtime_kind in {"linein", "multicast_linein"}:
        return True
    if broadcast_id:
        try:
            record = fetch_active_broadcast(str(broadcast_id).strip())
        except Exception:
            record = None
        if isinstance(record, dict):
            return str(record.get("runtime_kind") or "").strip().lower() in {"linein", "multicast_linein"}
    return str(meta.get("broadcast_type") or meta.get("type") or "").strip().lower() in {"line-in", "linein", "multicast line-in"}


def default_ipv4_multicast_interface():
    probe = None
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("8.8.8.8", 53))
        address = str(probe.getsockname()[0] or "").strip()
        if address and not address.startswith("127."):
            return address
    except OSError:
        pass
    finally:
        if probe is not None:
            probe.close()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_DGRAM):
            address = str(info[4][0] or "").strip()
            if address and not address.startswith("127."):
                return address
    except OSError:
        pass
    return None


def normalize_multicast_socket_destination(address):
    if not isinstance(address, tuple) or len(address) < 2:
        return None
    host = str(address[0] or "").split("%", 1)[0].strip()
    if not host:
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    if not ip.is_multicast:
        return None
    try:
        port = int(address[1])
    except (TypeError, ValueError):
        return None
    if port < 1 or port > 65535:
        return None
    return str(ip), port


def close_multicast_gateway_source():
    global multicast_gateway_source_sock
    if multicast_gateway_source_sock is None:
        return
    try:
        multicast_gateway_source_sock.close()
    except OSError:
        pass
    multicast_gateway_source_sock = None


def connect_multicast_gateway_source():
    global multicast_gateway_source_sock, multicast_gateway_source_next_retry
    if multicast_gateway_source_sock is not None:
        return multicast_gateway_source_sock
    now = time.monotonic()
    if now < multicast_gateway_source_next_retry:
        return None
    multicast_gateway_source_next_retry = now + 5.0
    infos = socket.getaddrinfo(MULTICAST_GATEWAY_HOST, MULTICAST_GATEWAY_PORT, socket.AF_UNSPEC, socket.SOCK_DGRAM)
    family, _socktype, _proto, _canonname, sockaddr = infos[0]
    sock = socket.socket(family, socket.SOCK_DGRAM)
    sock.connect(sockaddr)
    multicast_gateway_source_sock = sock
    multicast_gateway_source_next_retry = 0.0
    return multicast_gateway_source_sock


def forward_multicast_packet(payload, address, port, family=None, ttl=None):
    destination = normalize_multicast_socket_destination((address, port))
    if destination is None:
        return False
    address, port = destination
    data = bytes(payload or b"")
    if not data:
        return False
    header = {"address": address, "port": port}
    if family == socket.AF_INET6 or ":" in address:
        header["family"] = 6
    else:
        header["family"] = 4
    if ttl not in (None, ""):
        try:
            header["ttl"] = int(ttl)
        except (TypeError, ValueError):
            pass
    with multicast_gateway_source_lock:
        try:
            sock = connect_multicast_gateway_source()
            if sock is None:
                return False
            sock.send(
                encode_local_source_packet(
                    address,
                    port,
                    data,
                    family=socket.AF_INET6 if header.get("family") == 6 else socket.AF_INET,
                    ttl=header.get("ttl"),
                )
            )
            return True
        except OSError:
            close_multicast_gateway_source()
            return False


def socket_multicast_ttl(sock):
    try:
        if sock.family == socket.AF_INET:
            value = sock.getsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL)
        elif sock.family == socket.AF_INET6:
            value = sock.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS)
        else:
            return None
    except OSError:
        return None
    if isinstance(value, bytes):
        if len(value) >= 4:
            return struct.unpack("!I", value[:4])[0]
        if len(value) == 1:
            return value[0]
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def install_multicast_gateway_sendto_patch():
    global multicast_socket_sendto_patched
    if multicast_socket_sendto_patched:
        return
    original_sendto = socket.socket.sendto

    forward_queue = deque(maxlen=512)
    forward_wakeup = threading.Event()

    def forward_worker():
        while True:
            forward_wakeup.wait()
            forward_wakeup.clear()
            while True:
                try:
                    data, host, port, family, ttl = forward_queue.popleft()
                except IndexError:
                    break
                try:
                    forward_multicast_packet(data, host, port, family=family, ttl=ttl)
                except Exception:
                    pass

    threading.Thread(target=forward_worker, daemon=True).start()

    def patched_sendto(sock, data, *args):
        address = None
        if len(args) == 1:
            address = args[0]
        elif len(args) >= 2:
            address = args[1]
        destination = normalize_multicast_socket_destination(address)
        if destination is not None and sock.type == socket.SOCK_DGRAM:
            host, port = destination
            ttl = socket_multicast_ttl(sock)
            try:
                forward_queue.append((bytes(data), host, port, sock.family, ttl))
                forward_wakeup.set()
            except Exception:
                pass
        return original_sendto(sock, data, *args)

    socket.socket.sendto = patched_sendto
    multicast_socket_sendto_patched = True


def get_dict_db_connection():
    if pymysql is None:
        raise RuntimeError("PyMySQL is not installed")
    return pymysql.connect(
        host=DB_HOST,
        user=DB_USER,
        password=DB_PASS,
        database=DB_NAME,
        cursorclass=pymysql.cursors.DictCursor,
    )


def sip_table_columns(cur, table):
    cur.execute(f"SHOW COLUMNS FROM `{table}`")
    return {row["Field"] for row in cur.fetchall() if row.get("Field")}


def ensure_multicast_rtp_schema():
    conn = get_dict_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE TABLE IF NOT EXISTS `{MULTICAST_RTP_TABLE}` ("
                "`id` INT NOT NULL AUTO_INCREMENT, "
                "`name` VARCHAR(255) NOT NULL DEFAULT '', "
                "`direction` VARCHAR(16) NOT NULL DEFAULT 'output', "
                "`address` VARCHAR(100) NOT NULL DEFAULT '', "
                "`port` INT NOT NULL DEFAULT 0, "
                "`codec` VARCHAR(8) NOT NULL DEFAULT 'PCMU', "
                "`payload_type` INT NULL DEFAULT NULL, "
                "`packet_ms` INT NOT NULL DEFAULT 20, "
                "`standby_mode` VARCHAR(16) NOT NULL DEFAULT 'stop', "
                "`standby_sources` MEDIUMTEXT NULL, "
                "`standby_msg_action` VARCHAR(16) NOT NULL DEFAULT 'stop', "
                "`standby_msg_priority` VARCHAR(12) NOT NULL DEFAULT 'Emergency', "
                "`emergency_sources` MEDIUMTEXT NULL, "
                "`amp_master` VARCHAR(8) NOT NULL DEFAULT '0', "
                "`amp_page` VARCHAR(8) NOT NULL DEFAULT '-10', "
                "`amp_bell` VARCHAR(8) NOT NULL DEFAULT '0', "
                "`amp_message` VARCHAR(8) NOT NULL DEFAULT 'mute', "
                "`amp_linein_broadcast` VARCHAR(8) NOT NULL DEFAULT '-10', "
                "`mute_priority_enabled` TINYINT(1) NOT NULL DEFAULT 0, "
                "`mute_priority` VARCHAR(12) NOT NULL DEFAULT 'High', "
                "`source_ips` TEXT NULL, "
                "`recipients` TEXT NULL, "
                "`broadcast_name` VARCHAR(255) NOT NULL DEFAULT '', "
                "`maximum_duration` INT NOT NULL DEFAULT 0, "
                "PRIMARY KEY (`id`), UNIQUE KEY `direction_address_port_unique` (`direction`, `address`, `port`)"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci"
            )
            columns = sip_table_columns(cur, MULTICAST_RTP_TABLE)
            additions = {
                "name": "`name` VARCHAR(255) NOT NULL DEFAULT ''",
                "direction": "`direction` VARCHAR(16) NOT NULL DEFAULT 'output'",
                "address": "`address` VARCHAR(100) NOT NULL DEFAULT ''",
                "port": "`port` INT NOT NULL DEFAULT 0",
                "codec": "`codec` VARCHAR(8) NOT NULL DEFAULT 'PCMU'",
                "payload_type": "`payload_type` INT NULL DEFAULT NULL",
                "packet_ms": "`packet_ms` INT NOT NULL DEFAULT 20",
                "standby_mode": "`standby_mode` VARCHAR(16) NOT NULL DEFAULT 'stop'",
                "standby_sources": "`standby_sources` MEDIUMTEXT NULL",
                "standby_msg_action": "`standby_msg_action` VARCHAR(16) NOT NULL DEFAULT 'stop'",
                "standby_msg_priority": "`standby_msg_priority` VARCHAR(12) NOT NULL DEFAULT 'Emergency'",
                "emergency_sources": "`emergency_sources` MEDIUMTEXT NULL",
                "amp_master": "`amp_master` VARCHAR(8) NOT NULL DEFAULT '0'",
                "amp_page": "`amp_page` VARCHAR(8) NOT NULL DEFAULT '-10'",
                "amp_bell": "`amp_bell` VARCHAR(8) NOT NULL DEFAULT '0'",
                "amp_message": "`amp_message` VARCHAR(8) NOT NULL DEFAULT 'mute'",
                "amp_linein_broadcast": "`amp_linein_broadcast` VARCHAR(8) NOT NULL DEFAULT '-10'",
                "mute_priority_enabled": "`mute_priority_enabled` TINYINT(1) NOT NULL DEFAULT 0",
                "mute_priority": "`mute_priority` VARCHAR(12) NOT NULL DEFAULT 'High'",
                "source_ips": "`source_ips` TEXT NULL",
                "recipients": "`recipients` TEXT NULL",
                "broadcast_name": "`broadcast_name` VARCHAR(255) NOT NULL DEFAULT ''",
                "maximum_duration": "`maximum_duration` INT NOT NULL DEFAULT 0",
            }
            for column, sql in additions.items():
                if column not in columns:
                    cur.execute(f"ALTER TABLE `{MULTICAST_RTP_TABLE}` ADD COLUMN {sql}")
            cur.execute(f"SHOW INDEX FROM `{MULTICAST_RTP_TABLE}` WHERE Key_name='address_port_unique'")
            if cur.fetchone():
                cur.execute(f"ALTER TABLE `{MULTICAST_RTP_TABLE}` DROP INDEX `address_port_unique`")
            cur.execute(f"SHOW INDEX FROM `{MULTICAST_RTP_TABLE}` WHERE Key_name='direction_address_port_unique'")
            if not cur.fetchone():
                cur.execute(f"ALTER TABLE `{MULTICAST_RTP_TABLE}` ADD UNIQUE KEY `direction_address_port_unique` (`direction`,`address`,`port`)")
        conn.commit()
    finally:
        conn.close()


def multicast_rtp_normalize_address(value):
    raw = str(value or "").strip()
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError as exc:
        raise ValueError("Enter a valid multicast address.") from exc
    if not ip.is_multicast:
        raise ValueError("Enter a multicast address.")
    if provisioning.reserved_multicast(ip):
        raise ValueError("IP reserved for provisioned consoles")
    return str(ip)


def multicast_rtp_clean_port(value, require_even=False):
    try:
        port = int(str(value or "").strip())
    except ValueError as exc:
        raise ValueError("Enter a valid UDP port.") from exc
    if port < 1 or port > 65535:
        raise ValueError("Enter a valid UDP port.")
    if require_even and port % 2 != 0:
        raise ValueError("Enter an even UDP port.")
    return port


def multicast_rtp_clean_codec(value):
    codec = str(value or "PCMU").strip().upper()
    if codec not in MULTICAST_RTP_CODECS:
        raise ValueError("Choose a valid codec.")
    return codec


def multicast_rtp_clean_payload_type(value, codec):
    codec = multicast_rtp_clean_codec(codec)
    fixed = MULTICAST_RTP_STATIC_PAYLOAD_TYPES.get(codec)
    raw = MULTICAST_RTP_CODECS[codec] if value in (None, "") else value
    try:
        payload_type = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("Enter a valid RTP payload type.") from exc
    if fixed is not None:
        if payload_type != fixed:
            raise ValueError(f"{multicast_rtp_codec_label(codec)} requires RTP payload type {fixed}.")
        return fixed
    if payload_type < 96 or payload_type > 127:
        raise ValueError("Dynamic RTP payload type must be between 96 and 127.")
    return payload_type


def multicast_rtp_clean_packet_ms(value):
    raw = str(value if value not in (None, "") else MULTICAST_RTP_DEFAULT_PACKET_MS).strip()
    try:
        packet_ms = int(raw)
    except ValueError as exc:
        raise ValueError("Enter a valid packet size.") from exc
    if packet_ms < MULTICAST_RTP_MIN_PACKET_MS or packet_ms > MULTICAST_RTP_MAX_PACKET_MS or packet_ms % 20 != 0:
        raise ValueError("Packet size must be a 20 ms increment between 20 and 200 ms.")
    return packet_ms


def multicast_rtp_codec_label(codec):
    token = multicast_rtp_clean_codec(codec)
    pcm_info = MULTICAST_RTP_PCM_FORMATS.get(token)
    return str(pcm_info.get("label")) if pcm_info else token


def multicast_rtp_codec_max_packet_ms(codec):
    """Validate a codec and return the configurable aggregation ceiling.

    PCM is split into MTU-sized RTP packets below this requested duration, so
    even high-rate formats can retain the standard 20-200 ms UI contract.
    """
    multicast_rtp_clean_codec(codec)
    return MULTICAST_RTP_MAX_PACKET_MS


def _resample_multicast_pcm_samples(samples, source_rate, target_rate):
    """Resample stereo integer samples while preserving an exact packet time.

    Downsampling uses a box average to avoid the worst aliases. Upsampling uses
    linear interpolation. Every supported rate contains an integer number of
    samples in 20 ms, so packets do not accumulate timing drift.
    """
    source = list(samples or ())
    source_rate = int(source_rate)
    target_rate = int(target_rate)
    if not source or source_rate <= 0 or target_rate <= 0:
        return []
    if source_rate == target_rate:
        return source
    target_count = int(round(len(source) * target_rate / source_rate))
    if target_count <= 0:
        return []

    output = []
    if target_rate < source_rate:
        for output_index in range(target_count):
            start = output_index * source_rate
            end = (output_index + 1) * source_rate
            first = start // target_rate
            last = min(len(source) - 1, (end - 1) // target_rate)
            left_total = 0
            right_total = 0
            total_weight = 0
            for source_index in range(first, last + 1):
                overlap_start = max(start, source_index * target_rate)
                overlap_end = min(end, (source_index + 1) * target_rate)
                weight = max(0, overlap_end - overlap_start)
                if weight:
                    left, right = source[source_index]
                    left_total += int(left) * weight
                    right_total += int(right) * weight
                    total_weight += weight
            if total_weight:
                output.append((int(round(left_total / total_weight)), int(round(right_total / total_weight))))
        return output

    last_index = len(source) - 1
    for output_index in range(target_count):
        position = output_index * source_rate
        source_index, remainder = divmod(position, target_rate)
        source_index = min(last_index, source_index)
        next_index = min(last_index, source_index + 1)
        left, right = source[source_index]
        next_left, next_right = source[next_index]
        if remainder:
            left = int(round((left * (target_rate - remainder) + next_left * remainder) / target_rate))
            right = int(round((right * (target_rate - remainder) + next_right * remainder) / target_rate))
        output.append((left, right))
    return output


def _pack_multicast_pcm_samples(info, samples):
    """Pack target-rate S16 sample tuples into the selected RTP wire format."""
    channels = int(info["channels"])
    sample_format = info["sample_format"]
    if sample_format == "s16le":
        pack_format = "<h" if channels == 1 else "<hh"
        return b"".join(struct.pack(pack_format, *sample) for sample in samples)
    if sample_format == "s16be":
        pack_format = ">h" if channels == 1 else ">hh"
        return b"".join(struct.pack(pack_format, *sample) for sample in samples)
    if sample_format == "u8":
        return bytes((value + 32768) >> 8 for sample in samples for value in sample)
    if sample_format in ("s24le", "s24be"):
        byte_order = "little" if sample_format.endswith("le") else "big"
        return b"".join(
            (int(value) << 8).to_bytes(3, byte_order, signed=True)
            for sample in samples for value in sample
        )
    if sample_format in ("s32le", "s32be"):
        prefix = "<" if sample_format.endswith("le") else ">"
        pack_format = prefix + ("i" if channels == 1 else "ii")
        return b"".join(struct.pack(pack_format, *(int(value) << 16 for value in sample)) for sample in samples)
    if sample_format in ("f32le", "f32be"):
        prefix = "<" if sample_format.endswith("le") else ">"
        pack_format = prefix + ("f" if channels == 1 else "ff")
        return b"".join(struct.pack(pack_format, *(value / 32768.0 for value in sample)) for sample in samples)
    if sample_format in ("f64le", "f64be"):
        prefix = "<" if sample_format.endswith("le") else ">"
        pack_format = prefix + ("d" if channels == 1 else "dd")
        return b"".join(struct.pack(pack_format, *(value / 32768.0 for value in sample)) for sample in samples)
    raise ValueError("Choose a valid PCM codec.")


def encode_multicast_pcm_payload(codec, payload):
    """Stateless fallback conversion for canonical endpoint PCM.

    The live sender uses :class:`MulticastPcmTranscoder`, backed by
    libswresample through PyAV. This fallback keeps isolated callers and
    reduced installations functional if PyAV cannot be initialized.
    """
    token = multicast_rtp_clean_codec(codec)
    info = MULTICAST_RTP_PCM_FORMATS.get(token)
    if not info:
        raise ValueError("Choose a valid PCM codec.")
    data = normalize_endpoint_pcm_frame(payload, accept_legacy_ulaw=False)
    channels = int(info["channels"])
    if info["sample_rate"] == ENDPOINT_PCM_SAMPLE_RATE and info["sample_format"] == "s16le" and channels == 2:
        return data
    samples = _resample_multicast_pcm_samples(
        struct.iter_unpack("<hh", data),
        ENDPOINT_PCM_SAMPLE_RATE,
        info["sample_rate"],
    )
    if channels == 1:
        samples = [(int(round((left + right) / 2)),) for left, right in samples]
    return _pack_multicast_pcm_samples(info, samples)


class MulticastPcmTranscoder:
    """Stateful, filtered conversion from canonical PCM to RTP PCM."""

    def __init__(self, codec):
        self.codec = multicast_rtp_clean_codec(codec)
        self.info = MULTICAST_RTP_PCM_FORMATS[self.codec]
        self.channels = int(self.info["channels"])
        self.sample_rate = int(self.info["sample_rate"])
        self._av = None
        self._resampler = None
        self._pts = 0
        needs_resample = self.sample_rate != ENDPOINT_PCM_SAMPLE_RATE or self.channels != ENDPOINT_PCM_CHANNELS
        if needs_resample:
            try:
                import av
                from av.audio.resampler import AudioResampler

                self._av = av
                self._resampler = AudioResampler(
                    format="s16",
                    layout="mono" if self.channels == 1 else "stereo",
                    rate=self.sample_rate,
                )
            except Exception as exc:
                log(f"multicast pcm resampler init failed codec={self.codec}: {exc}")

    def _pack_frames(self, frames):
        encoded = bytearray()
        unpack_format = "<h" if self.channels == 1 else "<hh"
        for frame in frames:
            byte_count = frame.samples * self.channels * 2
            pcm = bytes(frame.planes[0])[:byte_count]
            encoded.extend(_pack_multicast_pcm_samples(self.info, struct.iter_unpack(unpack_format, pcm)))
        return bytes(encoded)

    def feed(self, payload):
        data = normalize_endpoint_pcm_frame(payload, accept_legacy_ulaw=False)
        if self._resampler is None:
            return encode_multicast_pcm_payload(self.codec, data)
        frame = self._av.AudioFrame(
            format="s16",
            layout="stereo",
            samples=ENDPOINT_PCM_SAMPLES_PER_CHANNEL,
        )
        frame.sample_rate = ENDPOINT_PCM_SAMPLE_RATE
        frame.pts = self._pts
        self._pts += ENDPOINT_PCM_SAMPLES_PER_CHANNEL
        frame.planes[0].update(data)
        return self._pack_frames(self._resampler.resample(frame))

    def drain(self):
        if self._resampler is None:
            return b""
        try:
            return self._pack_frames(self._resampler.resample(None))
        except Exception:
            return b""

    def close(self):
        self._resampler = None
        self._av = None


def _multicast_float_to_s16(value):
    if not math.isfinite(value):
        return 0
    return max(-32768, min(32767, int(round(float(value) * 32768.0))))


def decode_multicast_pcm_payload(codec, payload):
    """Convert a raw multicast PCM packet to canonical endpoint PCM."""
    token = multicast_rtp_clean_codec(codec)
    info = MULTICAST_RTP_PCM_FORMATS.get(token)
    if not info:
        raise ValueError("Choose a valid PCM codec.")
    data = bytes(payload or b"")
    channels = int(info["channels"])
    sample_width = int(info["sample_width"])
    frame_width = channels * sample_width
    data = data[:len(data) - (len(data) % frame_width)]
    sample_format = info["sample_format"]
    if sample_format == "s16le":
        samples = list(struct.iter_unpack("<h" if channels == 1 else "<hh", data))
    elif sample_format == "s16be":
        samples = list(struct.iter_unpack(">h" if channels == 1 else ">hh", data))
    elif sample_format == "u8":
        samples = [
            tuple((data[index + channel] - 128) << 8 for channel in range(channels))
            for index in range(0, len(data), channels)
        ]
    elif sample_format in ("s24le", "s24be"):
        byte_order = "little" if sample_format.endswith("le") else "big"
        samples = [
            tuple(
                int.from_bytes(
                    data[index + channel * sample_width:index + (channel + 1) * sample_width],
                    byte_order,
                    signed=True,
                ) >> 8
                for channel in range(channels)
            )
            for index in range(0, len(data), frame_width)
        ]
    elif sample_format in ("s32le", "s32be"):
        prefix = "<" if sample_format.endswith("le") else ">"
        unpack_format = prefix + ("i" if channels == 1 else "ii")
        samples = [tuple(value >> 16 for value in sample) for sample in struct.iter_unpack(unpack_format, data)]
    elif sample_format in ("f32le", "f32be"):
        prefix = "<" if sample_format.endswith("le") else ">"
        unpack_format = prefix + ("f" if channels == 1 else "ff")
        samples = [tuple(_multicast_float_to_s16(value) for value in sample) for sample in struct.iter_unpack(unpack_format, data)]
    elif sample_format in ("f64le", "f64be"):
        prefix = "<" if sample_format.endswith("le") else ">"
        unpack_format = prefix + ("d" if channels == 1 else "dd")
        samples = [tuple(_multicast_float_to_s16(value) for value in sample) for sample in struct.iter_unpack(unpack_format, data)]
    else:
        raise ValueError("Choose a valid PCM codec.")
    if channels == 1:
        samples = [(sample[0], sample[0]) for sample in samples]
    samples = _resample_multicast_pcm_samples(samples, info["sample_rate"], ENDPOINT_PCM_SAMPLE_RATE)
    return b"".join(struct.pack("<hh", left, right) for left, right in samples)


def multicast_rtp_clean_standby_mode(value):
    mode = str(value or "stop").strip().lower()
    if mode not in MULTICAST_RTP_STANDBY_MODES:
        raise ValueError("Choose a valid standby behaviour.")
    return mode


def multicast_rtp_clean_msg_action(value):
    action = str(value or "stop").strip().lower()
    if action not in MULTICAST_RTP_STANDBY_MSG_ACTIONS:
        raise ValueError("Choose a valid standby message action.")
    return action


def multicast_rtp_gain_options(selected):
    """Build <option> markup for an amplify dropdown: Mute at the top, then
    +20 dB down to -40 dB."""
    selected = str(selected or "0").strip().lower()
    opts = [f'<option value="mute"{" selected" if selected == "mute" else ""}>Mute</option>']
    for db in range(MULTICAST_RTP_AMP_MAX_DB, MULTICAST_RTP_AMP_MIN_DB - 1, -1):
        if db > 0:
            label = f"+{db} dB"
        elif db < 0:
            label = f"{db} dB"
        else:
            label = "0 dB"
        is_sel = selected == str(db)
        opts.append(f'<option value="{db}"{" selected" if is_sel else ""}>{label}</option>')
    return "".join(opts)


def multicast_rtp_clean_msg_priority(value):
    priority = str(value or "High").strip().title()
    if priority not in VALID_MESSAGE_PRIORITIES:
        raise ValueError("Choose a valid message priority.")
    return priority


def multicast_rtp_clean_gain(value, default="0"):
    """Normalize an amplify field to either 'mute' or a clamped integer dB
    string. Falls back to ``default`` for blank/garbage input."""
    raw = str(value if value not in (None, "") else default).strip().lower()
    if raw == "mute":
        return "mute"
    try:
        db = int(round(float(raw)))
    except (TypeError, ValueError):
        raw = str(default).strip().lower()
        if raw == "mute":
            return "mute"
        try:
            db = int(round(float(raw)))
        except (TypeError, ValueError):
            db = 0
    db = max(MULTICAST_RTP_AMP_MIN_DB, min(MULTICAST_RTP_AMP_MAX_DB, db))
    return str(db)


def multicast_rtp_gain_factor(spec):
    """Return a linear amplitude multiplier for an amplify spec. 'mute' -> 0.0,
    0 dB -> 1.0."""
    if spec == "mute":
        return 0.0
    try:
        db = float(spec)
    except (TypeError, ValueError):
        return 1.0
    return 10.0 ** (db / 20.0)


def multicast_rtp_combine_gain(a, b):
    """Sum two gain specs (dB) into one clamped spec; 'mute' is absorbing."""
    if a == "mute" or b == "mute":
        return "mute"
    try:
        total = int(round(float(a))) + int(round(float(b)))
    except (TypeError, ValueError):
        total = 0
    total = max(MULTICAST_RTP_AMP_MIN_DB, min(MULTICAST_RTP_AMP_MAX_DB, total))
    return str(total)


def apply_gain_ulaw_frame(frame, spec):
    """Apply a gain spec to a u-law frame, returning a new u-law frame. Fast
    paths for the common no-op (0 dB) and mute cases."""
    if spec == "mute":
        return ULAW_SILENCE_FRAME
    if spec in (None, "0", 0):
        return frame
    factor = multicast_rtp_gain_factor(spec)
    if factor == 1.0:
        return frame
    if factor == 0.0:
        return ULAW_SILENCE_FRAME
    out = bytearray(len(frame))
    for i in range(len(frame)):
        sample = int(ULAW_TO_LINEAR_TABLE[frame[i]] * factor)
        if sample > 32767:
            sample = 32767
        elif sample < -32768:
            sample = -32768
        out[i] = LINEAR_TO_ULAW_TABLE[sample & 0xFFFF]
    return bytes(out)


def apply_gain_endpoint_pcm_frame(frame, spec):
    """Apply gain directly to canonical S16LE stereo endpoint audio."""
    if spec == "mute":
        return ENDPOINT_PCM_SILENCE_FRAME
    frame = normalize_endpoint_pcm_frame(frame, accept_legacy_ulaw=False)
    if spec in (None, "0", 0):
        return frame
    factor = multicast_rtp_gain_factor(spec)
    if factor == 1.0:
        return frame
    if factor == 0.0:
        return ENDPOINT_PCM_SILENCE_FRAME
    out = bytearray(len(frame))
    for index, (sample,) in enumerate(struct.iter_unpack("<h", frame)):
        amplified = max(-32768, min(32767, int(sample * factor)))
        struct.pack_into("<h", out, index * 2, amplified)
    return bytes(out)


def multicast_rtp_parse_source(url):
    """Parse a single background audio source string into a descriptor.

    Accepts http(s) URLs and rtp://host:port addresses. Returns a dict with a
    ``kind`` of ``http``, ``multicast`` or ``unicast`` plus the normalized
    ``url``. Raises ValueError on anything that isn't a supported source.
    """
    raw = str(url or "").strip()
    if not raw:
        raise ValueError("Enter a stream URL.")
    lowered = raw.lower()
    if lowered.startswith("http://") or lowered.startswith("https://"):
        return {"kind": "http", "url": raw, "host": "", "port": 0}
    if lowered.startswith("rtp://"):
        rest = raw[6:]
        rest = rest.split("/", 1)[0]
        if rest.startswith("["):
            host, _, tail = rest[1:].partition("]")
            port_part = tail[1:] if tail.startswith(":") else ""
        else:
            host, _, port_part = rest.partition(":")
        host = host.strip()
        port_part = port_part.strip()
        if not host or not port_part:
            raise ValueError("Enter an rtp:// address as rtp://host:port.")
        try:
            port = int(port_part)
        except ValueError as exc:
            raise ValueError("Enter a valid rtp:// port.") from exc
        if port < 1 or port > 65535:
            raise ValueError("Enter a valid rtp:// port.")
        kind = "unicast"
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_multicast:
                kind = "multicast"
        except ValueError:
            kind = "unicast"
        return {"kind": kind, "url": raw, "host": host, "port": port}
    raise ValueError("Enter an http(s) URL or rtp://host:port address.")


def multicast_rtp_clean_source_list(value):
    """Normalize a background source list into validated network and Line-in sources."""
    items = []
    if isinstance(value, (list, tuple)):
        items = list(value)
    else:
        text = str(value or "").strip()
        if text:
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    items = parsed
                else:
                    items = [text]
            except (ValueError, TypeError):
                items = [line for line in text.splitlines()]
    cleaned = []
    for item in items:
        if isinstance(item, dict) and str(item.get("kind") or "network").strip().lower() == "linein":
            input_id = str(item.get("input_id") or "").strip()
            if not input_id:
                raise ValueError("Select a Line-in source.")
            system_source = next((source for source in sound_card_input_sources() if source["id"] == input_id), None)
            if system_source:
                device_id = system_source["device_id"]
            elif input_id.isdigit():
                input_row = sound_card_row(input_id)
                if not input_row or str(input_row.get("direction") or "output").strip().lower() != "input":
                    raise ValueError("Select an available Line-in source.")
                input_config = sound_card_input_config(input_row)
                if not input_config.get("enabled", True):
                    raise ValueError("Select an available Line-in source.")
                input_is_running = sound_card_input_worker_active(input_id)
                device_id = "" if input_is_running else str(input_config.get("device_id") or "")
            else:
                raise ValueError("Select an available Line-in source.")
            fallback = str(item.get("fallback") or "unplugged").strip().lower()
            if fallback not in {"unplugged", "silence"}:
                raise ValueError("Choose a valid Line-in failover option.")
            try:
                silence_seconds = int(item.get("silence_seconds", 30))
            except (TypeError, ValueError) as exc:
                raise ValueError("Enter a valid minimum silence threshold.") from exc
            if silence_seconds < 1 or silence_seconds > 86400:
                raise ValueError("Minimum silence threshold must be between 1 and 86400 seconds.")
            cleaned.append({"kind": "linein", "input_id": input_id, "device_id": device_id, "fallback": fallback, "silence_seconds": silence_seconds})
            if len(cleaned) >= MULTICAST_RTP_MAX_STANDBY_SOURCES:
                break
            continue
        if isinstance(item, dict):
            item = item.get("address", item.get("url"))
        url = str(item or "").strip()
        if not url:
            continue
        multicast_rtp_parse_source(url)
        cleaned.append(url)
        if len(cleaned) >= MULTICAST_RTP_MAX_STANDBY_SOURCES:
            break
    return cleaned


def multicast_rtp_unicast_port_in_use(port):
    """Best-effort check whether a UDP port can be bound locally. Used to warn
    when a unicast RTP background source targets a port already in use."""
    try:
        port = int(port)
    except (TypeError, ValueError):
        return False
    if port < 1 or port > 65535:
        return False
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", port))
        return False
    except OSError:
        return True
    finally:
        sock.close()


def multicast_rtp_standby_port_conflicts(source_urls):
    conflicts = []
    for source in source_urls or []:
        if isinstance(source, dict):
            if str(source.get("kind") or "network").lower() != "network":
                continue
            source = source.get("address") or source.get("url")
        try:
            parsed = multicast_rtp_parse_source(source)
        except ValueError:
            continue
        if parsed["kind"] == "unicast" and multicast_rtp_unicast_port_in_use(parsed["port"]):
            conflicts.append(parsed["port"])
    return conflicts


def multicast_rtp_clean_values(values, *, require_even=True):
    name = str(values.get("name") or "").strip()
    if not name:
        raise ValueError("Name is required.")
    standby_mode = multicast_rtp_clean_standby_mode(values.get("standby_mode"))
    standby_sources = multicast_rtp_clean_source_list(values.get("standby_sources"))
    msg_action = multicast_rtp_clean_msg_action(values.get("standby_msg_action"))
    emergency_sources = multicast_rtp_clean_source_list(values.get("emergency_sources"))
    codec = multicast_rtp_clean_codec(values.get("codec"))
    payload_type = multicast_rtp_clean_payload_type(values.get("payload_type"), codec)
    packet_ms = multicast_rtp_clean_packet_ms(values.get("packet_ms"))
    max_packet_ms = multicast_rtp_codec_max_packet_ms(codec)
    if packet_ms > max_packet_ms:
        raise ValueError(f"Packet size for {multicast_rtp_codec_label(codec)} must not exceed {max_packet_ms} ms.")
    if standby_mode == "rebroadcast" and not standby_sources:
        raise ValueError("Add at least one background audio source.")
    if standby_mode == "rebroadcast" and msg_action == "emergency" and not emergency_sources:
        raise ValueError("Add at least one emergency stream.")
    return {
        "name": name,
        "direction": "output",
        "address": multicast_rtp_normalize_address(values.get("address")),
        "port": multicast_rtp_clean_port(values.get("port"), require_even=require_even),
        "codec": codec,
        "payload_type": payload_type,
        "packet_ms": packet_ms,
        "standby_mode": standby_mode,
        "standby_sources": json.dumps(standby_sources),
        "standby_msg_action": multicast_rtp_clean_msg_action(values.get("standby_msg_action")),
        "standby_msg_priority": multicast_rtp_clean_msg_priority(values.get("standby_msg_priority")),
        "emergency_sources": json.dumps(emergency_sources),
        "amp_master": multicast_rtp_clean_gain(values.get("amp_master"), MULTICAST_RTP_AMP_DEFAULTS["amp_master"]),
        "amp_page": multicast_rtp_clean_gain(values.get("amp_page"), MULTICAST_RTP_AMP_DEFAULTS["amp_page"]),
        "amp_bell": multicast_rtp_clean_gain(values.get("amp_bell"), MULTICAST_RTP_AMP_DEFAULTS["amp_bell"]),
        "amp_message": multicast_rtp_clean_gain(values.get("amp_message"), MULTICAST_RTP_AMP_DEFAULTS["amp_message"]),
        "amp_linein_broadcast": multicast_rtp_clean_gain(values.get("amp_linein_broadcast"), MULTICAST_RTP_LINEIN_AMP_DEFAULT),
        "mute_priority_enabled": 1 if str(values.get("mute_priority_enabled") or "").strip().lower() in ("1", "on", "true", "yes") else 0,
        "mute_priority": multicast_rtp_clean_msg_priority(values.get("mute_priority")),
    }


def multicast_rtp_clean_source_ips(value):
    raw_values = value if isinstance(value, (list, tuple)) else str(value or "").replace("\n", ",").split(",")
    result = []
    for raw in raw_values:
        token = str(raw or "").strip()
        if not token:
            continue
        try:
            normalized = str(ipaddress.ip_address(token))
        except ValueError as exc:
            raise ValueError(f"Enter a valid source IP address: {token}") from exc
        if normalized not in result:
            result.append(normalized)
    return result


def multicast_rtp_clean_input_values(values, *, require_even=True):
    name = str(values.get("name") or "").strip()
    if not name:
        raise ValueError("Name is required.")
    recipients = [str(item).strip() for item in (values.get("recipients") or []) if str(item).strip()]
    if not recipients:
        raise ValueError("Choose at least one recipient.")
    try:
        maximum_duration = max(0, int(str(values.get("maximum_duration") or "0").strip()))
    except ValueError as exc:
        raise ValueError("Enter a valid time limit.") from exc
    return {
        "name": name,
        "direction": "input",
        "address": multicast_rtp_normalize_address(values.get("address")),
        "port": multicast_rtp_clean_port(values.get("port"), require_even=require_even),
        "source_ips": json.dumps(multicast_rtp_clean_source_ips(values.get("source_ips"))),
        "recipients": json.dumps(recipients),
        "broadcast_name": str(values.get("broadcast_name") or "").strip()[:255],
        "maximum_duration": maximum_duration,
    }


def multicast_rtp_form_values(form, row=None):
    row = row or {}
    selected_codec = multicast_rtp_clean_codec(row.get("codec") or "PCMU")
    selected_payload_type = multicast_rtp_clean_payload_type(row.get("payload_type"), selected_codec)
    defaults = {
        "name": str(row.get("name") or ""),
        "address": str(row.get("address") or ""),
        "port": str(row.get("port") or ""),
        "codec": selected_codec,
        "payload_type": str(selected_payload_type),
        "packet_ms": str(row.get("packet_ms") or MULTICAST_RTP_DEFAULT_PACKET_MS),
        "standby_mode": str(row.get("standby_mode") or "stop"),
        "standby_sources": json.dumps(multicast_rtp_clean_source_list(row.get("standby_sources"))) if row else "[]",
        "standby_msg_action": str(row.get("standby_msg_action") or "stop"),
        "standby_msg_priority": str(row.get("standby_msg_priority") or "Emergency"),
        "emergency_sources": json.dumps(multicast_rtp_clean_source_list(row.get("emergency_sources"))) if row else "[]",
        "amp_master": multicast_rtp_clean_gain(row.get("amp_master"), MULTICAST_RTP_AMP_DEFAULTS["amp_master"]),
        "amp_page": multicast_rtp_clean_gain(row.get("amp_page"), MULTICAST_RTP_AMP_DEFAULTS["amp_page"]),
        "amp_bell": multicast_rtp_clean_gain(row.get("amp_bell"), MULTICAST_RTP_AMP_DEFAULTS["amp_bell"]),
        "amp_message": multicast_rtp_clean_gain(row.get("amp_message"), MULTICAST_RTP_AMP_DEFAULTS["amp_message"]),
        "amp_linein_broadcast": multicast_rtp_clean_gain(row.get("amp_linein_broadcast"), MULTICAST_RTP_LINEIN_AMP_DEFAULT),
        "mute_priority_enabled": "1" if str(row.get("mute_priority_enabled") or "0").strip() in ("1", "on", "true", "yes", "True") else "0",
        "mute_priority": str(row.get("mute_priority") or "High"),
    }
    result = {key: str(form.get(key, defaults[key]) if form is not None else defaults[key]).strip() for key in defaults}
    if form is not None:
        result["mute_priority_enabled"] = "1" if str(form.get("mute_priority_enabled") or "").strip() else "0"
    return result


MULTICAST_RTP_COLUMNS = (
    "`id`, `name`, `direction`, `address`, `port`, `codec`, `payload_type`, `packet_ms`, "
    "`standby_mode`, `standby_sources`, `standby_msg_action`, "
    "`standby_msg_priority`, `emergency_sources`, "
    "`amp_master`, `amp_page`, `amp_bell`, `amp_message`, `amp_linein_broadcast`, "
    "`mute_priority_enabled`, `mute_priority`, `source_ips`, `recipients`, `broadcast_name`, `maximum_duration`"
)


def multicast_rtp_rows():
    ensure_multicast_rtp_schema()
    return sip_query_all(
        f"SELECT {MULTICAST_RTP_COLUMNS} FROM `{MULTICAST_RTP_TABLE}` ORDER BY `name` ASC, `id` ASC"
    )


def multicast_rtp_row(row_id):
    ensure_multicast_rtp_schema()
    rows = sip_query_all(
        f"SELECT {MULTICAST_RTP_COLUMNS} FROM `{MULTICAST_RTP_TABLE}` WHERE id=%s LIMIT 1",
        (row_id,),
    )
    return rows[0] if rows else None


def multicast_rtp_notify_config_changed():
    """Best-effort nudge so the runtime reconciles standby broadcasters after a
    config change. Safe to call from the web process where the runtime module
    is not loaded (the runtime also reconciles from the DB periodically)."""
    runtime = globals().get("multicast_rtp_runtime")
    if runtime is not None and hasattr(runtime, "reconcile_standby"):
        try:
            runtime.reconcile_standby()
        except Exception as exc:
            log(f"multicast rtp standby reconcile error: {exc}")


def multicast_rtp_rows_for_targets(targets):
    tokens = {str(target or "").strip() for target in targets or [] if str(target or "").strip()}
    rows = [row for row in multicast_rtp_rows() if str(row.get("direction") or "output").lower() == "output"]
    if any(token.lower() == "all" for token in tokens):
        return rows
    wanted_ids = set()
    for token in tokens:
        lowered = token.lower()
        if lowered.startswith("stream-"):
            _, _, suffix = lowered.partition("-")
            if suffix.isdigit():
                wanted_ids.add(suffix)
        elif lowered.isdigit():
            wanted_ids.add(lowered)
    return [row for row in rows if str(row.get("id")) in wanted_ids]


HTTP_REQUEST_AUDIO_COLUMNS = {
    "audio_stop_url": "TEXT DEFAULT NULL",
    "multicast_codec": "VARCHAR(16) NOT NULL DEFAULT 'PCMU'",
    "multicast_range_start": "VARCHAR(15) NOT NULL DEFAULT '224.0.0.0'",
    "multicast_range_end": "VARCHAR(15) NOT NULL DEFAULT '239.255.255.255'",
    "multicast_port_start": f"INT NOT NULL DEFAULT {HTTP_REQUEST_MULTICAST_PORT_RANGE[0]}",
    "multicast_port_end": f"INT NOT NULL DEFAULT {HTTP_REQUEST_MULTICAST_PORT_RANGE[1]}",
    "multicast_start_delay_ms": f"INT NOT NULL DEFAULT {HTTP_REQUEST_MULTICAST_DELAY_MS}",
    "simultaneous_mode": "VARCHAR(8) NOT NULL DEFAULT 'allow'",
}
HTTP_REQUEST_EXTRA_COLUMNS = {
    **HTTP_REQUEST_AUDIO_COLUMNS,
    "status_check": "VARCHAR(8) NOT NULL DEFAULT 'disabled'",
    "template_id": "CHAR(64) DEFAULT NULL",
    "template_values": "LONGTEXT DEFAULT NULL",
}
HTTP_REQUEST_COLUMNS = (
    "name", "method", "url", "body", "auth_type", "auth_username", "auth_password",
    "auth_header_name", "auth_header_value", "headers_json", "timeout", "include_audio_only",
    *HTTP_REQUEST_EXTRA_COLUMNS,
)
HTTP_REQUEST_COLUMN_LIST = ", ".join(f"`{name}`" for name in HTTP_REQUEST_COLUMNS)
HTTP_REQUEST_TEMPLATE_KEYS = set(HTTP_REQUEST_COLUMNS) - {"headers_json", "template_id", "template_values", "name"}


HTTP_REQUEST_TEMPLATE_MAX_XML_BYTES = 5 * 1024 * 1024
HTTP_REQUEST_TEMPLATE_UPLOAD_LIMIT = "5 MB"
HTTP_REQUEST_TEMPLATE_MAX_FIELD_LENGTH = 4096
HTTP_REQUEST_TEMPLATE_FIELD_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
HTTP_REQUEST_TEMPLATE_FIELD_REFERENCE = re.compile(r"\$\{field:([^{}]*)\}")
HTTP_REQUEST_TEMPLATE_FIELD_TYPES = {"text", "password", "number", "textarea", "select"}


class HttpRequestTemplateTreeBuilder(ET.TreeBuilder):
    def doctype(self, name, public_id, system_id):
        raise ValueError("XML templates cannot contain a document type declaration.")


def http_request_template_text(element):
    if len(element):
        raise ValueError(f"<{element.tag}> must contain text. Use CDATA for an XML request body.")
    return element.text or ""


def http_request_parse_template(data):
    if not data or len(data) > HTTP_REQUEST_TEMPLATE_MAX_XML_BYTES:
        raise ValueError(f"Choose an XML template up to {HTTP_REQUEST_TEMPLATE_UPLOAD_LIMIT}.")
    try:
        xml = data.decode("utf-8-sig")
        if "\x00" in xml:
            raise ValueError("The template must be well-formed UTF-8 XML.")
        parser = ET.XMLParser(encoding="utf-8", target=HttpRequestTemplateTreeBuilder())
        root = ET.fromstring(xml, parser=parser)
    except (UnicodeError, ET.ParseError) as exc:
        raise ValueError("The template must be well-formed UTF-8 XML.") from exc
    if root.tag != "http-endpoint-template":
        raise ValueError("The root element must be <http-endpoint-template>.")
    sections = {}
    for child in root:
        if child.tag not in {"title", "description", "fields", "request"} or child.tag in sections:
            raise ValueError(f"Unexpected or repeated template element <{child.tag}>.")
        sections[child.tag] = child
    title = http_request_template_text(sections["title"]).strip() if "title" in sections else ""
    if not title or len(title) > 255:
        raise ValueError("Provide a template title up to 255 characters.")
    description = http_request_template_text(sections["description"]).strip() if "description" in sections else ""
    if len(description.encode("utf-8")) > 65535:
        raise ValueError("The template description must be 65,535 bytes or fewer.")

    fields = {}
    for element in sections.get("fields", ()):
        key = element.get("name", "")
        kind = element.get("type", "text")
        if element.tag != "field" or not HTTP_REQUEST_TEMPLATE_FIELD_NAME.fullmatch(key) or key in fields:
            raise ValueError("Each <field> needs a unique name beginning with a letter.")
        if kind not in HTTP_REQUEST_TEMPLATE_FIELD_TYPES:
            raise ValueError(f"Unsupported field type for {key}.")
        options = {}
        for option in element:
            value = option.get("value", "")
            if kind != "select" or option.tag != "option" or not value or value in options:
                raise ValueError(f"Select field {key} needs unique, nonempty option values.")
            options[value] = http_request_template_text(option).strip() or value
        if kind == "select" and not options:
            raise ValueError(f"Select field {key} needs at least one option.")
        required = element.get("required", "false")
        if required not in {"true", "false"}:
            raise ValueError(f"Set required to true or false for field {key}.")
        field = {
            "label": element.get("label", "").strip() or key,
            "type": kind,
            "required": required == "true",
            "default": element.get("default", ""),
            "options": options,
        }
        field["default"] = http_request_clean_template_field(field, field["default"], check_required=False)
        fields[key] = field

    request = {}
    headers = []
    for element in sections.get("request", ()):
        key = element.tag
        if key == "header":
            name = element.get("name", "").strip()
            if not name:
                raise ValueError("Each <header> needs a name.")
            headers.append({"name": name, "value": http_request_template_text(element).strip()})
        elif key in HTTP_REQUEST_TEMPLATE_KEYS and key not in request:
            value = http_request_template_text(element)
            request[key] = value if key in {"body", "auth_password"} else value.strip()
        else:
            raise ValueError(f"Unexpected or repeated request setting <{key}>.")
    if not request.get("url"):
        raise ValueError("The template needs a <request> with a <url>.")
    sources = [*request.values(), *(value for header in headers for value in header.values())]
    for source in sources:
        for key in HTTP_REQUEST_TEMPLATE_FIELD_REFERENCE.findall(source):
            if key not in fields:
                raise ValueError(f"The request references an undefined field named {key!r}.")
    return {"title": title, "description": description, "fields": fields, "request": request, "headers": headers}


def http_request_clean_template_field(field, value, *, check_required=True):
    label = field["label"]
    if field["type"] in {"number", "select"}:
        value = value.strip()
    if len(value) > HTTP_REQUEST_TEMPLATE_MAX_FIELD_LENGTH or "\x00" in value:
        raise ValueError(f"{label} contains invalid text or exceeds {HTTP_REQUEST_TEMPLATE_MAX_FIELD_LENGTH} characters.")
    if not value.strip() and check_required and field["required"]:
        raise ValueError(f"{label} is required.")
    if value and field["type"] == "number" and not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)", value):
        raise ValueError(f"Enter a number for {label}.")
    if value and field["type"] == "select" and value not in field["options"]:
        raise ValueError(f"Choose a valid option for {label}.")
    return value


def http_request_expand_template(template, values):
    fields = {key: http_request_clean_template_field(field, values[key]) for key, field in template["fields"].items()}

    def expand(text):
        result = HTTP_REQUEST_TEMPLATE_FIELD_REFERENCE.sub(lambda match: fields[match.group(1)], text)
        if len(result.encode("utf-8")) > 65535:
            raise ValueError("An expanded request setting exceeds 65,535 bytes.")
        return result

    return {
        **{key: expand(value) for key, value in template["request"].items()},
        "headers": [{key: expand(value) for key, value in header.items()} for header in template["headers"]],
    }


def ensure_httprequest_schema():
    conn = get_dict_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE TABLE IF NOT EXISTS `{HTTP_REQUEST_TABLE}` ("
                "`id` INT NOT NULL AUTO_INCREMENT, "
                "`name` VARCHAR(255) NOT NULL DEFAULT '', "
                "`method` VARCHAR(10) NOT NULL DEFAULT 'POST', "
                "`url` TEXT DEFAULT NULL, "
                "`body` TEXT DEFAULT NULL, "
                "`auth_type` VARCHAR(32) NOT NULL DEFAULT 'none', "
                "`auth_username` VARCHAR(255) NOT NULL DEFAULT '', "
                "`auth_password` VARCHAR(255) NOT NULL DEFAULT '', "
                "`auth_header_name` VARCHAR(255) NOT NULL DEFAULT '', "
                "`auth_header_value` TEXT DEFAULT NULL, "
                "`headers_json` LONGTEXT DEFAULT NULL, "
                "`timeout` INT NOT NULL DEFAULT 30, "
                "`include_audio_only` TINYINT NOT NULL DEFAULT 1, "
                + ", ".join(f"`{name}` {spec}" for name, spec in HTTP_REQUEST_EXTRA_COLUMNS.items()) + ", "
                "PRIMARY KEY (`id`)"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci"
            )
            columns = sip_table_columns(cur, HTTP_REQUEST_TABLE)
            additions = {
                "name": "`name` VARCHAR(255) NOT NULL DEFAULT ''",
                "method": "`method` VARCHAR(10) NOT NULL DEFAULT 'POST'",
                "url": "`url` TEXT DEFAULT NULL",
                "body": "`body` TEXT DEFAULT NULL",
                "auth_type": "`auth_type` VARCHAR(32) NOT NULL DEFAULT 'none'",
                "auth_username": "`auth_username` VARCHAR(255) NOT NULL DEFAULT ''",
                "auth_password": "`auth_password` VARCHAR(255) NOT NULL DEFAULT ''",
                "auth_header_name": "`auth_header_name` VARCHAR(255) NOT NULL DEFAULT ''",
                "auth_header_value": "`auth_header_value` TEXT DEFAULT NULL",
                "headers_json": "`headers_json` LONGTEXT DEFAULT NULL",
                "timeout": "`timeout` INT NOT NULL DEFAULT 30",
                "include_audio_only": "`include_audio_only` TINYINT NOT NULL DEFAULT 1",
                **{name: f"`{name}` {spec}" for name, spec in HTTP_REQUEST_EXTRA_COLUMNS.items()},
            }
            for column, sql in additions.items():
                if column not in columns:
                    try:
                        cur.execute(f"ALTER TABLE `{HTTP_REQUEST_TABLE}` ADD COLUMN {sql}")
                    except pymysql.err.OperationalError as exc:
                        if not exc.args or exc.args[0] != pymysql.constants.ER.DUP_FIELDNAME:
                            raise
            cur.execute(
                f"CREATE TABLE IF NOT EXISTS `{HTTP_REQUEST_TEMPLATE_TABLE}` ("
                "`id` CHAR(64) NOT NULL PRIMARY KEY, "
                "`title` VARCHAR(255) NOT NULL, "
                "`description` TEXT NOT NULL, "
                "`definition` LONGTEXT NOT NULL"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci"
            )
        conn.commit()
    finally:
        conn.close()


def http_request_clean_method(value):
    method = str(value or "POST").strip().upper()
    if method not in HTTP_REQUEST_METHODS:
        raise ValueError("Choose a valid HTTP method.")
    return method


def http_request_clean_auth_type(value):
    auth_type = str(value or "none").strip().lower()
    if auth_type not in HTTP_REQUEST_AUTH_TYPES:
        raise ValueError("Choose a valid authentication type.")
    return auth_type


def http_request_clean_timeout(value):
    raw = str(value if value not in (None, "") else HTTP_REQUEST_DEFAULT_TIMEOUT).strip()
    try:
        timeout = int(raw)
    except ValueError as exc:
        raise ValueError("Enter a valid timeout.") from exc
    if timeout < 1 or timeout > 600:
        raise ValueError("Timeout must be between 1 and 600 seconds.")
    return timeout


def http_request_form_headers(form, row=None):
    row = row or {}
    defaults = sip_clean_headers(row.get("headers") if isinstance(row.get("headers"), list) else row.get("headers_json"))
    if form is None:
        return defaults or [{"name": "", "value": ""}]
    names = form.getlist("header_name") if hasattr(form, "getlist") else []
    values = form.getlist("header_value") if hasattr(form, "getlist") else []
    headers = []
    for index in range(max(len(names), len(values))):
        headers.append(
            {
                "name": str(names[index] if index < len(names) else "").strip(),
                "value": str(values[index] if index < len(values) else "").strip(),
            }
        )
    return headers or [{"name": "", "value": ""}]


def http_request_multicast_range(start, end):
    start = str(start or "").strip()
    end = str(end or "").strip()
    if not (start or end):
        start, end = HTTP_REQUEST_MULTICAST_RANGE
    try:
        first, last = ipaddress.IPv4Address(start or end), ipaddress.IPv4Address(end or start)
    except ipaddress.AddressValueError as exc:
        raise ValueError("Enter an IPv4 multicast address or address range.") from exc
    if not first.is_multicast or not last.is_multicast or first > last:
        raise ValueError("Enter an IPv4 multicast range with the start at or before the end.")
    return first, last


def http_request_multicast_port_range(start, end):
    first, last = multicast_rtp_clean_port(start), multicast_rtp_clean_port(end)
    if first > last:
        raise ValueError("Enter a UDP port range with the start at or before the end.")
    if first == last and first % 2:
        raise ValueError("The UDP port range must contain an even port.")
    return first, last


def http_request_multicast_delay_ms(value):
    try:
        delay = int(str(value).strip())
    except ValueError as exc:
        raise ValueError("Enter a valid RTP start delay in milliseconds.") from exc
    if not 0 <= delay <= HTTP_REQUEST_MULTICAST_MAX_DELAY_MS:
        raise ValueError(f"RTP start delay must be between 0 and {HTTP_REQUEST_MULTICAST_MAX_DELAY_MS} ms.")
    return delay


def http_request_form_values(form, row=None):
    row = row or {}
    range_start = row.get("multicast_range_start")
    range_end = row.get("multicast_range_end")
    include_audio_only_default = row.get("include_audio_only")
    if include_audio_only_default is None:
        include_audio_only_default = "1"
    else:
        include_audio_only_default = "1" if int(include_audio_only_default) else "0"
    values = {
        "name": str(row.get("name") or ""),
        "method": http_request_clean_method(row.get("method") or "POST"),
        "url": str(row.get("url") or ""),
        "body": str(row.get("body") or ""),
        "auth_type": http_request_clean_auth_type(row.get("auth_type") or "none"),
        "auth_username": str(row.get("auth_username") or ""),
        "auth_password": str(row.get("auth_password") or ""),
        "auth_header_name": str(row.get("auth_header_name") or ""),
        "auth_header_value": str(row.get("auth_header_value") or ""),
        "timeout": str(row.get("timeout") or HTTP_REQUEST_DEFAULT_TIMEOUT),
        "status_check": row.get("status_check") or "disabled",
        "include_audio_only": include_audio_only_default,
        "audio_stop_url": str(row.get("audio_stop_url") or ""),
        "multicast_codec": row.get("multicast_codec") or "PCMU",
        "multicast_range_start": range_start or range_end or HTTP_REQUEST_MULTICAST_RANGE[0],
        "multicast_range_end": range_end or range_start or HTTP_REQUEST_MULTICAST_RANGE[1],
        "multicast_port_start": row.get("multicast_port_start") or HTTP_REQUEST_MULTICAST_PORT_RANGE[0],
        "multicast_port_end": row.get("multicast_port_end") or HTTP_REQUEST_MULTICAST_PORT_RANGE[1],
        "multicast_start_delay_ms": row.get("multicast_start_delay_ms", HTTP_REQUEST_MULTICAST_DELAY_MS),
        "simultaneous_mode": row.get("simultaneous_mode") or "allow",
        "headers": http_request_form_headers(None, row),
    }
    if form is None:
        return values
    audio_values = {key: str(form.get(key, values[key])).strip() for key in HTTP_REQUEST_AUDIO_COLUMNS}
    if "multicast_addresses" in form:
        start, _, end = str(form.get("multicast_addresses") or "").partition("-")
        audio_values.update(multicast_range_start=start.strip(), multicast_range_end=end.strip())
    return {
        "name": str(form.get("name", values["name"])).strip(),
        "method": str(form.get("method", values["method"])).strip().upper(),
        "url": str(form.get("url", values["url"])).strip(),
        "body": str(form.get("body", values["body"])),
        "auth_type": str(form.get("auth_type", values["auth_type"])).strip().lower(),
        "auth_username": str(form.get("auth_username", values["auth_username"])).strip(),
        "auth_password": str(form.get("auth_password", values["auth_password"])),
        "auth_header_name": str(form.get("auth_header_name", values["auth_header_name"])).strip(),
        "auth_header_value": str(form.get("auth_header_value", values["auth_header_value"])),
        "timeout": str(form.get("timeout", values["timeout"])).strip(),
        "status_check": form.get("status_check", values["status_check"]),
        "include_audio_only": "0" if form.get("skip_audio_only") else "1",
        **audio_values,
        "headers": http_request_form_headers(form, row),
    }


def http_request_clean_values(values):
    name = str(values.get("name") or "").strip()
    url = str(values.get("url") or "").strip()
    if not name:
        raise ValueError("Name is required.")
    if len(name) > 255:
        raise ValueError("Name must be 255 characters or fewer.")
    if not url:
        raise ValueError("URL is required.")
    status_check = values.get("status_check") or "disabled"
    if status_check not in HTTP_REQUEST_STATUS_MODES:
        raise ValueError("Choose a valid status check.")
    http_request_media_sections(url, {})
    audio_stop_url = ""
    codec = "PCMU"
    range_start, range_end = HTTP_REQUEST_MULTICAST_RANGE
    port_start, port_end = HTTP_REQUEST_MULTICAST_PORT_RANGE
    start_delay_ms = HTTP_REQUEST_MULTICAST_DELAY_MS
    mode = "allow"
    if HTTP_REQUEST_MULTICAST_RE.search(url):
        audio_stop_url = str(values.get("audio_stop_url") or "").strip()
        if audio_stop_url.lower() == "none":
            audio_stop_url = ""
        http_request_media_sections(audio_stop_url, {})
        codec = multicast_rtp_clean_codec(values.get("multicast_codec"))
        range_start, range_end = http_request_multicast_range(
            values.get("multicast_range_start"), values.get("multicast_range_end"),
        )
        port_start, port_end = http_request_multicast_port_range(
            values.get("multicast_port_start", port_start),
            values.get("multicast_port_end", port_end),
        )
        start_delay_ms = http_request_multicast_delay_ms(values.get("multicast_start_delay_ms", start_delay_ms))
        mode = values.get("simultaneous_mode") or mode
        if mode not in HTTP_REQUEST_SIMULTANEOUS_MODES:
            raise ValueError("Choose a valid simultaneous broadcast mode.")
    auth_type = http_request_clean_auth_type(values.get("auth_type"))
    auth_username = str(values.get("auth_username") or "").strip()
    auth_password = str(values.get("auth_password") or "")
    auth_header_name = str(values.get("auth_header_name") or "").strip()
    auth_header_value = str(values.get("auth_header_value") or "")
    if max(len(auth_username), len(auth_password), len(auth_header_name)) > 255:
        raise ValueError("Username, password, and API Key header name must each be 255 characters or fewer.")
    if auth_type in {"basic", "digest"} and not auth_username:
        raise ValueError("Username is required for the selected authentication type.")
    if auth_type == "apikey":
        if not auth_header_name:
            raise ValueError("Header name is required for API Key authentication.")
        if ":" in auth_header_name or "\r" in auth_header_name or "\n" in auth_header_name:
            raise ValueError("API Key header name is invalid.")
        if "\r" in auth_header_value or "\n" in auth_header_value:
            raise ValueError("API Key header value is invalid.")
    return {
        "name": name,
        "method": http_request_clean_method(values.get("method")),
        "url": url,
        "body": str(values.get("body") or ""),
        "auth_type": auth_type,
        "auth_username": auth_username,
        "auth_password": auth_password,
        "auth_header_name": auth_header_name,
        "auth_header_value": auth_header_value,
        "headers": sip_clean_headers(values.get("headers") or []),
        "timeout": http_request_clean_timeout(values.get("timeout")),
        "status_check": status_check,
        "include_audio_only": 0 if values.get("include_audio_only") in (0, "0") else 1,
        "audio_stop_url": audio_stop_url,
        "multicast_codec": codec,
        "multicast_range_start": str(range_start),
        "multicast_range_end": str(range_end),
        "multicast_port_start": port_start,
        "multicast_port_end": port_end,
        "multicast_start_delay_ms": start_delay_ms,
        "simultaneous_mode": mode,
    }


def http_request_rows():
    ensure_httprequest_schema()
    return sip_query_all(
        f"SELECT r.*, t.`title` AS template_name FROM `{HTTP_REQUEST_TABLE}` r "
        f"LEFT JOIN `{HTTP_REQUEST_TEMPLATE_TABLE}` t ON t.`id`=r.`template_id` "
        "ORDER BY r.`name` ASC, r.`id` ASC"
    )


def http_request_row(row_id):
    ensure_httprequest_schema()
    rows = sip_query_all(
        f"SELECT * FROM `{HTTP_REQUEST_TABLE}` WHERE id=%s LIMIT 1",
        (row_id,),
    )
    return rows[0] if rows else None


def http_request_template_transaction(template_id, statements):
    conn = get_dict_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id FROM `{HTTP_REQUEST_TEMPLATE_TABLE}` WHERE id=%s FOR UPDATE", (template_id,)
            )
            if not cur.fetchone():
                raise ValueError("HTTP template not found.")
            for sql, params in statements:
                cur.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def http_request_rows_for_targets(targets):
    tokens = {str(target or "").strip() for target in targets or [] if str(target or "").strip()}
    rows = http_request_rows()
    if any(token.lower() == "all" for token in tokens):
        return rows
    wanted_ids = set()
    for token in tokens:
        lowered = token.lower()
        if lowered.startswith("request-"):
            _, _, suffix = lowered.partition("-")
            if suffix.isdigit():
                wanted_ids.add(suffix)
        elif lowered.isdigit():
            wanted_ids.add(lowered)
    return [row for row in rows if str(row.get("id")) in wanted_ids]


def http_request_split_message_variable_parameters(raw):
    """Split comma-delimited vs parameters while preserving dropdown brackets."""
    parts, current, bracket_depth, paren_depth = [], [], 0, 0
    for char in str(raw or ""):
        if char == "[":
            bracket_depth += 1
        elif char == "]" and bracket_depth:
            bracket_depth -= 1
        elif char == "(" and bracket_depth == 0:
            paren_depth += 1
        elif char == ")" and paren_depth:
            paren_depth -= 1
        if char == "," and bracket_depth == 0 and paren_depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    parts.append("".join(current).strip())
    return parts


def http_request_message_variable_definition(raw):
    parts = http_request_split_message_variable_parameters(raw)
    if len(parts) < 3:
        return None
    brand, name = parts[0].strip(), parts[1].strip()
    raw_kind = parts[2].strip()
    kind = raw_kind.lower()
    default = ",".join(parts[3:]).strip() if len(parts) > 3 else ""
    if not name or not re.fullmatch(r"[A-Za-z0-9 _.-]+", name):
        return None
    options, option_labels, minimum, maximum = [], [], 1, 100
    if kind in {"txt", "num", "abc"}:
        pass
    elif kind == "r_-_":
        kind = "range"
    elif kind.startswith("r_"):
        match = re.fullmatch(r"r_(-?\d+(?:\.\d+)?)_(-?\d+(?:\.\d+)?)", kind)
        if not match:
            return None
        minimum, maximum = float(match.group(1)), float(match.group(2))
        if minimum > maximum:
            minimum, maximum = maximum, minimum
        kind = "range"
    elif kind.startswith("dd["):
        dropdown_match = re.fullmatch(r"dd\[([^\]]*)\](?:\(([^)]*)\))?", raw_kind, re.IGNORECASE)
        if not dropdown_match:
            return None
        options = [item.strip() for item in dropdown_match.group(1).split(",") if item.strip()]
        if not options:
            return None
        labels = [item.strip() for item in (dropdown_match.group(2) or "").split(",")]
        option_labels = [labels[index] if index < len(labels) and labels[index] else option
                         for index, option in enumerate(options)]
        kind = "dropdown"
    else:
        return None
    canonical = json.dumps([brand.casefold(), name.casefold(), kind, minimum, maximum,
                            [item.casefold() for item in options],
                            [item.casefold() for item in option_labels]], separators=(",", ":"))
    key = "vs_" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:20]
    return {"brand": brand, "name": name, "type": kind, "default": default, "options": options,
            "option_labels": option_labels,
            "min": minimum, "max": maximum, "key": key}


def http_request_message_variable_definitions(rows=None):
    definitions = {}
    for row in rows if rows is not None else http_request_rows():
        sources = [row.get("url"), row.get("audio_stop_url"), row.get("body"), row.get("auth_header_value")]
        for header in sip_clean_headers(row.get("headers_json")):
            sources.extend((header.get("name"), header.get("value")))
        for source in sources:
            for match in HTTP_REQUEST_MESSAGE_VARIABLE_RE.finditer(str(source or "")):
                definition = http_request_message_variable_definition(match.group(1))
                if definition:
                    definitions.setdefault(definition["key"], definition)
    return list(definitions.values())


SERVICE_MONITOR_MESSAGE_FIELDS = (
    "enabled", "send_all", "groups", "shortmessage", "longmessage",
    "icon", "color", "audio", "priority", "vendor_specific", "expires",
)


def ensure_servicemonitor_schema():
    conn = get_dict_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE TABLE IF NOT EXISTS `{SERVICE_MONITOR_TABLE}` ("
                "`id` INT NOT NULL AUTO_INCREMENT, "
                "`name` VARCHAR(255) NOT NULL DEFAULT '', "
                "`monitor_type` VARCHAR(32) NOT NULL DEFAULT 'ping', "
                "`check_interval` INT NOT NULL DEFAULT 60, "
                "`disabled` TINYINT NOT NULL DEFAULT 0, "
                "`host` VARCHAR(255) NOT NULL DEFAULT '', "
                "`port` INT NOT NULL DEFAULT 0, "
                "`http_url` TEXT DEFAULT NULL, "
                "`http_fail_codes` TEXT DEFAULT NULL, "
                "`uk_base_url` TEXT DEFAULT NULL, "
                "`uk_api_key` VARCHAR(512) NOT NULL DEFAULT '', "
                "`uk_monitor` VARCHAR(255) NOT NULL DEFAULT '', "
                "`last_state` VARCHAR(16) NOT NULL DEFAULT 'unchecked', "
                "`last_checked` DATETIME DEFAULT NULL, "
                "`last_error` TEXT DEFAULT NULL, "
                "`retries` INT NOT NULL DEFAULT 5, "
                "`wait_for_up` INT NOT NULL DEFAULT 0, "
                "`fail_count` INT NOT NULL DEFAULT 0, "
                "`down_broadcast_id` VARCHAR(64) DEFAULT NULL, "
                + "".join(
                    f"`{direction}_{field}` {sql}, "
                    for direction in ("down", "up")
                    for field, sql in (
                        ("enabled", "TINYINT NOT NULL DEFAULT 0"),
                        ("send_all", "TINYINT NOT NULL DEFAULT 0"),
                        ("groups", "TEXT DEFAULT NULL"),
                        ("shortmessage", "TEXT DEFAULT NULL"),
                        ("longmessage", "TEXT DEFAULT NULL"),
                        ("icon", "VARCHAR(255) NOT NULL DEFAULT ''"),
                        ("color", "VARCHAR(16) NOT NULL DEFAULT ''"),
                        ("audio", "TEXT DEFAULT NULL"),
                        ("priority", "VARCHAR(16) NOT NULL DEFAULT 'Normal'"),
                        ("vendor_specific", "LONGTEXT DEFAULT NULL"),
                        ("expires", "VARCHAR(255) NOT NULL DEFAULT 'manual'"),
                    )
                )
                + "PRIMARY KEY (`id`)"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci"
            )
            columns = sip_table_columns(cur, SERVICE_MONITOR_TABLE)
            additions = {
                "name": "`name` VARCHAR(255) NOT NULL DEFAULT ''",
                "monitor_type": "`monitor_type` VARCHAR(32) NOT NULL DEFAULT 'ping'",
                "check_interval": "`check_interval` INT NOT NULL DEFAULT 60",
                "disabled": "`disabled` TINYINT NOT NULL DEFAULT 0",
                "host": "`host` VARCHAR(255) NOT NULL DEFAULT ''",
                "port": "`port` INT NOT NULL DEFAULT 0",
                "http_url": "`http_url` TEXT DEFAULT NULL",
                "http_fail_codes": "`http_fail_codes` TEXT DEFAULT NULL",
                "uk_base_url": "`uk_base_url` TEXT DEFAULT NULL",
                "uk_api_key": "`uk_api_key` VARCHAR(512) NOT NULL DEFAULT ''",
                "uk_monitor": "`uk_monitor` VARCHAR(255) NOT NULL DEFAULT ''",
                "last_state": "`last_state` VARCHAR(16) NOT NULL DEFAULT 'unchecked'",
                "last_checked": "`last_checked` DATETIME DEFAULT NULL",
                "last_error": "`last_error` TEXT DEFAULT NULL",
                "retries": "`retries` INT NOT NULL DEFAULT 5",
                "wait_for_up": "`wait_for_up` INT NOT NULL DEFAULT 0",
                "fail_count": "`fail_count` INT NOT NULL DEFAULT 0",
                "down_broadcast_id": "`down_broadcast_id` VARCHAR(64) DEFAULT NULL",
            }
            for direction in ("down", "up"):
                additions[f"{direction}_enabled"] = f"`{direction}_enabled` TINYINT NOT NULL DEFAULT 0"
                additions[f"{direction}_send_all"] = f"`{direction}_send_all` TINYINT NOT NULL DEFAULT 0"
                additions[f"{direction}_groups"] = f"`{direction}_groups` TEXT DEFAULT NULL"
                additions[f"{direction}_shortmessage"] = f"`{direction}_shortmessage` TEXT DEFAULT NULL"
                additions[f"{direction}_longmessage"] = f"`{direction}_longmessage` TEXT DEFAULT NULL"
                additions[f"{direction}_icon"] = f"`{direction}_icon` VARCHAR(255) NOT NULL DEFAULT ''"
                additions[f"{direction}_color"] = f"`{direction}_color` VARCHAR(16) NOT NULL DEFAULT ''"
                additions[f"{direction}_audio"] = f"`{direction}_audio` TEXT DEFAULT NULL"
                additions[f"{direction}_priority"] = f"`{direction}_priority` VARCHAR(16) NOT NULL DEFAULT 'Normal'"
                additions[f"{direction}_vendor_specific"] = f"`{direction}_vendor_specific` LONGTEXT DEFAULT NULL"
                additions[f"{direction}_expires"] = f"`{direction}_expires` VARCHAR(255) NOT NULL DEFAULT 'manual'"
            for column, sql in additions.items():
                if column not in columns:
                    cur.execute(f"ALTER TABLE `{SERVICE_MONITOR_TABLE}` ADD COLUMN {sql}")
        conn.commit()
    finally:
        conn.close()


SERVICE_MONITOR_COLUMNS = (
    "`id`, `name`, `monitor_type`, `check_interval`, `disabled`, `host`, `port`, "
    "`http_url`, `http_fail_codes`, `uk_base_url`, `uk_api_key`, `uk_monitor`, "
    "`last_state`, `last_checked`, `last_error`, `retries`, `wait_for_up`, `fail_count`, `down_broadcast_id`, "
    + ", ".join(
        f"`{direction}_{field}`"
        for direction in ("down", "up")
        for field in ("enabled", "send_all", "groups", "shortmessage", "longmessage",
                      "icon", "color", "audio", "priority", "vendor_specific", "expires")
    )
)


def service_monitor_rows():
    ensure_servicemonitor_schema()
    return sip_query_all(
        f"SELECT {SERVICE_MONITOR_COLUMNS} FROM `{SERVICE_MONITOR_TABLE}` ORDER BY `name` ASC, `id` ASC"
    )


def service_monitor_row(row_id):
    ensure_servicemonitor_schema()
    rows = sip_query_all(
        f"SELECT {SERVICE_MONITOR_COLUMNS} FROM `{SERVICE_MONITOR_TABLE}` WHERE id=%s LIMIT 1",
        (row_id,),
    )
    return rows[0] if rows else None


def service_monitor_clean_type(value):
    monitor_type = str(value or "ping").strip().lower()
    if monitor_type not in SERVICE_MONITOR_TYPES:
        raise ValueError("Choose a valid monitor type.")
    return monitor_type


def service_monitor_clean_interval(value):
    raw = str(value if value not in (None, "") else SERVICE_MONITOR_DEFAULT_INTERVAL).strip()
    try:
        interval = int(float(raw))
    except (TypeError, ValueError) as exc:
        raise ValueError("Enter a valid check interval.") from exc
    if interval < SERVICE_MONITOR_MIN_INTERVAL or interval > SERVICE_MONITOR_MAX_INTERVAL:
        raise ValueError(
            f"Check interval must be between {SERVICE_MONITOR_MIN_INTERVAL} and {SERVICE_MONITOR_MAX_INTERVAL} seconds."
        )
    return interval


def service_monitor_clean_retries(value):
    raw = str(value if value not in (None, "") else SERVICE_MONITOR_DEFAULT_RETRIES).strip()
    try:
        retries = int(float(raw))
    except (TypeError, ValueError) as exc:
        raise ValueError("Enter a valid number of retries.") from exc
    if retries < SERVICE_MONITOR_MIN_RETRIES or retries > SERVICE_MONITOR_MAX_RETRIES:
        raise ValueError(
            f"Retries must be between {SERVICE_MONITOR_MIN_RETRIES} and {SERVICE_MONITOR_MAX_RETRIES}."
        )
    return retries


def service_monitor_clean_wait_for_up(value):
    raw = str(value if value not in (None, "") else SERVICE_MONITOR_DEFAULT_WAIT_FOR_UP).strip()
    try:
        wait = int(float(raw))
    except (TypeError, ValueError) as exc:
        raise ValueError("Enter a valid Wait for Up value.") from exc
    if wait < SERVICE_MONITOR_MIN_WAIT_FOR_UP or wait > SERVICE_MONITOR_MAX_WAIT_FOR_UP:
        raise ValueError(
            f"Wait for Up must be between {SERVICE_MONITOR_MIN_WAIT_FOR_UP} and {SERVICE_MONITOR_MAX_WAIT_FOR_UP} seconds."
        )
    return wait
    raw = str(value if value not in (None, "") else "").strip()
    if not raw:
        if required:
            raise ValueError("Port is required.")
        return 0
    try:
        port = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("Enter a valid port number.") from exc
    if port < 1 or port > 65535:
        raise ValueError("Port must be between 1 and 65535.")
    return port


def service_monitor_parse_fail_codes(value):
    if isinstance(value, list):
        tokens = value
    else:
        try:
            tokens = json.loads(value) if value else []
        except (TypeError, ValueError):
            tokens = [tok.strip() for tok in str(value or "").split(",")]
    cleaned = []
    for token in tokens:
        token = str(token or "").strip().lower()
        if not token:
            continue
        if token in SERVICE_MONITOR_HTTP_FAIL_TOKENS:
            if token not in cleaned:
                cleaned.append(token)
        elif token.isdigit() and 100 <= int(token) <= 599:
            if token not in cleaned:
                cleaned.append(token)
    return cleaned


def service_monitor_http_status_is_failure(status_code, fail_tokens):
    if status_code is None:
        return "noresponse" in fail_tokens
    try:
        code = int(status_code)
    except (TypeError, ValueError):
        return False
    if str(code) in fail_tokens:
        return True
    if "4xx" in fail_tokens and 400 <= code <= 499:
        return True
    if "5xx" in fail_tokens and 500 <= code <= 599:
        return True
    return False


def service_monitor_address(row):
    monitor_type = str(row.get("monitor_type") or "ping").strip().lower()
    host = str(row.get("host") or "").strip()
    port = int(row.get("port") or 0)
    if monitor_type == "http":
        return str(row.get("http_url") or "").strip()
    if monitor_type == "uptimekuma":
        base = str(row.get("uk_base_url") or "").strip()
        monitor = str(row.get("uk_monitor") or "").strip()
        return f"{monitor} @ {base}" if monitor else base
    if monitor_type in ("tcp", "sip") and host and port:
        return f"{host}:{port}"
    return host


def service_monitor_state_label(state):
    state = str(state or "unchecked").strip().lower()
    if state == "online":
        return "Monitor online"
    if state == "offline":
        return "Monitor offline"
    if state == "kuma_down":
        return "Uptime Kuma down"
    if state == "disabled":
        return "Disabled"
    return "Unchecked"


def get_service_monitor_endpoint_status():
    endpoints = []
    for row in service_monitor_rows():
        row_id = row.get("id")
        disabled = bool(int(row.get("disabled") or 0))
        if disabled:
            state = "disabled"
        else:
            state = str(row.get("last_state") or "unchecked").strip().lower()
            if state not in ("online", "offline", "unchecked", "kuma_down"):
                state = "unchecked"
        monitor_type = str(row.get("monitor_type") or "ping").strip().lower()
        css_state = "offline" if state == "kuma_down" else state
        endpoints.append(
            {
                "id": f"monitor-{row_id}",
                "name": str(row.get("name") or f"Service Monitor {row_id}"),
                "address": service_monitor_address(row),
                "model": "",
                "status": service_monitor_state_label(state),
                "status_state": css_state,
                "type": f"{SERVICE_MONITOR_TYPE_LABELS.get(monitor_type, 'Monitor')} Monitor",
                "direction": "Input",
                "input_type": "Input",
                "input_capable": True,
                "output_capable": False,
                "bell_capable": False,
                "available": not disabled,
                "capabilities": ["input"],
            }
        )
    return {
        "module": SERVICE_MONITOR_MODULE,
        "display_name": SERVICE_MONITOR_NAME,
        "name": SERVICE_MONITOR_NAME,
        "description": SERVICE_MONITOR_DESCRIPTION,
        "input_type": "Input",
        "system_builtin": True,
        "enabled": True,
        "loaded": True,
        "trusted": True,
        "can_load": True,
        "input_capable": True,
        "output_capable": False,
        "endpoints": endpoints,
    }


def service_monitor_endpoint_count():
    try:
        return len(service_monitor_rows())
    except Exception as exc:
        log(f"service monitor endpoint count error: {exc}")
        return 0


def service_monitor_humanize_conn_error(exc):
    reason = exc
    if hasattr(exc, "reason") and getattr(exc, "reason") is not None:
        reason = getattr(exc, "reason")
    text = str(reason or exc or "").strip()
    lowered = text.lower()
    if isinstance(reason, (ConnectionRefusedError,)) or "refused" in lowered or "10061" in lowered:
        return "Host refused connection"
    if "unreachable" in lowered or "10065" in lowered or "no route" in lowered:
        return "Host unreachable"
    if "timed out" in lowered or "timeout" in lowered or isinstance(reason, socket.timeout):
        return "Connection timed out"
    if "name or service not known" in lowered or "getaddrinfo" in lowered or "nodename nor servname" in lowered or "name resolution" in lowered:
        return "Host name could not be resolved"
    return text or "Connection failed"


def service_monitor_probe_ping(host, timeout, *, count=4):
    host = str(host or "").strip()
    if not host:
        return False, "No host configured"
    timeout = max(1, int(timeout or 4))
    try:
        if os.name == "nt":
            args = ["ping", "-n", str(count), "-w", str(timeout * 1000), host]
        else:
            args = ["ping", "-c", str(count), "-W", str(timeout), host]
        result = subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=(timeout * count) + 6,
            text=True,
        )
        output = (result.stdout or "").strip()
        if result.returncode == 0:
            return True, output
        return False, output or "No ping reply"
    except subprocess.TimeoutExpired:
        return False, "Ping timed out"
    except Exception as exc:
        return False, str(exc)


def service_monitor_probe_tcp(host, port, timeout):
    host = str(host or "").strip()
    if not host or not port:
        return False, "No host/port configured"
    try:
        with socket.create_connection((host, int(port)), timeout=max(1, int(timeout or 4))):
            return True, f"TCP port {port} on {host} is open"
    except Exception as exc:
        return False, service_monitor_humanize_conn_error(exc)


def service_monitor_probe_http(url, fail_tokens, timeout):
    url = str(url or "").strip()
    if not url:
        return False, "No URL configured"
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = "http://" + url
    scheme_label = "HTTPS" if url.lower().startswith("https://") else "HTTP"
    request_obj = urllib.request.Request(url, headers={"User-Agent": "OpenPagingServer-Monitor"}, method="GET")
    status_code = None
    try:
        with urllib.request.urlopen(request_obj, timeout=max(1, int(timeout or 10))) as response:
            status_code = int(getattr(response, "status", 0) or response.getcode() or 0)
    except urllib.error.HTTPError as exc:
        status_code = int(exc.code)
    except Exception as exc:
        detail = service_monitor_humanize_conn_error(exc)
        if service_monitor_http_status_is_failure(None, fail_tokens):
            return False, detail
        return True, detail
    if service_monitor_http_status_is_failure(status_code, fail_tokens):
        return False, f"URL returned {scheme_label} code {status_code}"
    return True, f"URL returned {scheme_label} code {status_code}"


def service_monitor_probe_sip(host, port, timeout):
    host = str(host or "").strip()
    port = int(port or 5060)
    if not host:
        return False, "No host configured"
    timeout = max(1, int(timeout or 4))
    call_id = uuid.uuid4().hex
    branch = "z9hG4bK" + uuid.uuid4().hex[:16]
    tag = uuid.uuid4().hex[:8]
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(timeout)
        sock.bind(("", 0))
        local_ip = sock.getsockname()[0]
        local_port = sock.getsockname()[1]
        request = (
            f"OPTIONS sip:{host}:{port} SIP/2.0\r\n"
            f"Via: SIP/2.0/UDP {local_ip}:{local_port};branch={branch};rport\r\n"
            f"Max-Forwards: 70\r\n"
            f"From: <sip:monitor@{local_ip}>;tag={tag}\r\n"
            f"To: <sip:{host}:{port}>\r\n"
            f"Call-ID: {call_id}\r\n"
            f"CSeq: 1 OPTIONS\r\n"
            f"Contact: <sip:monitor@{local_ip}:{local_port}>\r\n"
            f"User-Agent: OpenPagingServer-Monitor\r\n"
            f"Content-Length: 0\r\n\r\n"
        )
        sock.sendto(request.encode("utf-8"), (host, port))
        data, _addr = sock.recvfrom(4096)
        first_line = data.decode("utf-8", "replace").splitlines()[0] if data else ""
        if "200" in first_line:
            return True, ""
        if first_line.upper().startswith("SIP/2.0"):
            return False, first_line.strip()
        return False, "Unexpected SIP response"
    except socket.timeout:
        return False, "No SIP response"
    except Exception as exc:
        return False, str(exc) or "SIP probe failed"
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


def service_monitor_fetch_kuma_metrics(base_url, api_key, timeout=10):
    base_url = str(base_url or "").strip().rstrip("/")
    if not base_url:
        raise ValueError("Uptime Kuma base URL is required.")
    if not re.match(r"^https?://", base_url, re.IGNORECASE):
        base_url = "http://" + base_url
    metrics_url = base_url + "/metrics"
    request_obj = urllib.request.Request(metrics_url, method="GET")
    token = base64.b64encode(f":{str(api_key or '')}".encode("utf-8")).decode("ascii")
    request_obj.add_header("Authorization", f"Basic {token}")
    request_obj.add_header("User-Agent", "OpenPagingServer-Monitor")
    with urllib.request.urlopen(request_obj, timeout=max(1, int(timeout or 10))) as response:
        return response.read().decode("utf-8", "replace")


SERVICE_MONITOR_KUMA_LABEL_RE = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')


def service_monitor_parse_kuma_status(metrics_text):
    """Return {monitor_name: up_bool} parsed from monitor_status metric lines."""
    monitors = {}
    for line in metrics_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or not line.startswith("monitor_status"):
            continue
        try:
            label_part = line[line.index("{") + 1:line.rindex("}")]
            value_part = line[line.rindex("}") + 1:].strip()
        except ValueError:
            continue
        labels = {}
        for match in SERVICE_MONITOR_KUMA_LABEL_RE.finditer(label_part):
            labels[match.group(1)] = match.group(2).replace('\\"', '"').replace("\\\\", "\\")
        name = labels.get("monitor_name")
        if not name:
            continue
        try:
            value = float(value_part.split()[0])
        except (ValueError, IndexError):
            continue
        monitors[name] = value == 1
    return monitors


def ensure_sound_card_schema():
    conn = get_dict_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE TABLE IF NOT EXISTS `{SOUND_CARD_TABLE}` ("
                "`id` INT NOT NULL AUTO_INCREMENT, "
                "`device_token` VARCHAR(64) NOT NULL, "
                "`device_name` VARCHAR(255) NOT NULL DEFAULT '', "
                "`direction` VARCHAR(16) NOT NULL DEFAULT 'output', "
                "`config_json` LONGTEXT NULL, "
                "PRIMARY KEY (`id`), UNIQUE KEY `device_token_unique` (`device_token`)"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci"
            )
            cur.execute(f"SHOW COLUMNS FROM `{SOUND_CARD_TABLE}`")
            columns = {str(row.get("Field") if isinstance(row, dict) else row[0]) for row in cur.fetchall()}
            if "direction" not in columns:
                cur.execute(f"ALTER TABLE `{SOUND_CARD_TABLE}` ADD COLUMN `direction` VARCHAR(16) NOT NULL DEFAULT 'output'")
            if "config_json" not in columns:
                cur.execute(f"ALTER TABLE `{SOUND_CARD_TABLE}` ADD COLUMN `config_json` LONGTEXT NULL")
        conn.commit()
    finally:
        conn.close()


def sound_card_rows():
    ensure_sound_card_schema()
    return sip_query_all(f"SELECT * FROM `{SOUND_CARD_TABLE}` ORDER BY device_name ASC, id ASC")


def sound_card_input_sources():
    return [
        {"id": f"alsa:{device['token']}", "name": str(device.get("name") or "Audio input"), "device_id": str(device.get("device_id") or "")}
        for device in sound_card_inputs()
    ]


def sound_system_is_enabled():
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM systemsettings WHERE parameter=%s LIMIT 1", ("sound_system_enabled",))
            row = cur.fetchone()
        return str(row[0] if row else "1").strip().lower() not in {"0", "false", "no", "off"}
    except Exception:
        return True
    finally:
        conn.close()


def sound_system_direct_bridge_is_enabled():
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM systemsettings WHERE parameter=%s LIMIT 1", ("allow_direct_line_bridge",))
            row = cur.fetchone()
        return str(row[0] if row else "1").strip().lower() in {"1", "true", "yes", "on"}
    except Exception:
        return False
    finally:
        conn.close()


def sound_system_master_volume():
    if not shutil.which("amixer"):
        return None
    for control in SOUND_CARD_VOLUME_CONTROLS:
        try:
            result = subprocess.run(["amixer", "sget", control], capture_output=True, text=True, timeout=3, check=False)
        except Exception:
            continue
        if result.returncode != 0:
            continue
        percentages = [int(value) for value in re.findall(r"\[(\d{1,3})%\]", result.stdout or "")]
        if percentages:
            return max(0, min(100, round(sum(percentages) / len(percentages))))
    return None


def sound_system_set_master_volume(value):
    volume = max(0, min(100, int(value)))
    if not shutil.which("amixer"):
        raise ValueError("ALSA mixer controls are unavailable.")
    controls = []
    for control in ("Master", "PCM"):
        try:
            current = subprocess.run(["amixer", "sget", control], capture_output=True, text=True, timeout=3, check=False)
        except Exception:
            continue
        if current.returncode == 0 and re.search(r"\[\d{1,3}%\]", current.stdout or ""):
            controls.append(control)
    if not controls:
        for control in SOUND_CARD_VOLUME_CONTROLS:
            try:
                current = subprocess.run(["amixer", "sget", control], capture_output=True, text=True, timeout=3, check=False)
            except Exception:
                continue
            if current.returncode == 0 and re.search(r"\[\d{1,3}%\]", current.stdout or ""):
                controls.append(control)
                break
    if not controls:
        raise ValueError("No system playback-volume control is available.")
    for control in controls:
        result = subprocess.run(["amixer", "sset", control, f"{volume}%", "unmute"], capture_output=True, text=True, timeout=3, check=False)
        if result.returncode != 0:
            raise ValueError((result.stderr or result.stdout or "Unable to change the system master volume.").strip())
    sound_card_alsa_store()
    return volume


def delete_sound_card_endpoints():
    ensure_sound_card_schema()
    conn = get_dict_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM `{SOUND_CARD_TABLE}`")
        conn.commit()
    finally:
        conn.close()
    runtime = sound_card_runtime
    if runtime is not None:
        runtime.clear_endpoints()
    now = time.monotonic()
    with module_status_lock:
        module_status_tasks.pop(SOUND_CARD_MODULE, None)
        module_status_cache[SOUND_CARD_MODULE] = {
            "payload": {
                "module": SOUND_CARD_MODULE,
                "display_name": SOUND_CARD_NAME,
                "name": SOUND_CARD_NAME,
                "count": 0,
                "endpoints": [],
                "enabled": False,
            },
            "error": None,
            "warning": None,
            "started_at": now,
            "updated_at": now,
        }


def sound_card_row(row_id):
    rows = sip_query_all(f"SELECT * FROM `{SOUND_CARD_TABLE}` WHERE id=%s LIMIT 1", (row_id,))
    return rows[0] if rows else None


def sound_card_device_token(device_id):
    try:
        import miniaudio
        raw = bytes(miniaudio.ffi.buffer(device_id))
    except Exception:
        raw = str(device_id or "").encode("utf-8", "replace")
    return hashlib.sha256(raw).hexdigest()


def sound_card_alsa_outputs(probe=False):
    """Enumerate ALSA playback hardware on headless Linux servers."""
    if os.name == "nt" or not shutil.which("aplay"):
        return []
    try:
        result = subprocess.run(
            ["aplay", "-l"], capture_output=True, text=True, timeout=4, check=False
        )
    except Exception as exc:
        log(f"sound card ALSA enumeration failed: {exc}")
        return []
    cards = {}
    pattern = re.compile(
        r"^card\s+(\d+):\s*([^\[]+)\[([^\]]+)\],\s*device\s+(\d+):\s*([^\[]+)\[([^\]]+)\]",
        re.IGNORECASE,
    )
    for line in (result.stdout or "").splitlines():
        match = pattern.match(line.strip())
        if not match:
            continue
        card_index, card_key, card_name, device_index, _device_key, device_name = match.groups()
        key = card_key.strip()
        cards.setdefault(key, {
            "card_index": card_index,
            "card_key": key,
            "card_name": card_name.strip(),
        })
    outputs = []
    for card in cards.values():
        card_index = card["card_index"]
        card_key = card["card_key"]
        stable_id = f"alsa-card:{card_key}"
        outputs.append({
            "token": sound_card_device_token(stable_id),
            "name": card["card_name"] or f"ALSA card {card_index}",
            "device_id": stable_id,
            "alsa_device": f"sysdefault:CARD={card_key}",
            "alsa_card": card_index,
            "backend": "alsa",
            "available": True,
        })
    return outputs


SOUND_CARD_VOLUME_CONTROLS = ("Master", "PCM", "Speaker", "Headphone")


def sound_card_alsa_volume(device_info):
    if not isinstance(device_info, dict) or device_info.get("backend") != "alsa":
        return None, ""
    card = str(device_info.get("alsa_card") or "").strip()
    if not card or not shutil.which("amixer"):
        return None, ""
    for control in SOUND_CARD_VOLUME_CONTROLS:
        try:
            result = subprocess.run(
                ["amixer", "-c", card, "sget", control],
                capture_output=True, text=True, timeout=3, check=False,
            )
        except Exception:
            continue
        if result.returncode != 0:
            continue
        percentages = [int(value) for value in re.findall(r"\[(\d{1,3})%\]", result.stdout or "")]
        if percentages:
            return max(0, min(100, round(sum(percentages) / len(percentages)))), control
    return None, ""


def sound_card_set_alsa_volume(device_info, value):
    volume = max(0, min(100, int(value)))
    _current, control = sound_card_alsa_volume(device_info)
    if not control:
        raise ValueError("This audio output does not expose a system playback-volume control.")
    card = str(device_info.get("alsa_card") or "").strip()
    controls = []
    for candidate in ("Master", "PCM"):
        result = subprocess.run(
            ["amixer", "-c", card, "sget", candidate],
            capture_output=True, text=True, timeout=3, check=False,
        )
        if result.returncode == 0 and re.search(r"\[\d{1,3}%\]", result.stdout or ""):
            controls.append(candidate)
    if not controls:
        controls.append(control)
    for candidate in controls:
        result = subprocess.run(
            ["amixer", "-c", card, "sset", candidate, f"{volume}%", "unmute"],
            capture_output=True, text=True, timeout=3, check=False,
        )
        if result.returncode != 0:
            raise ValueError((result.stderr or result.stdout or "Unable to change the system output level.").strip())
    sound_card_alsa_store(card)
    return volume


SOUND_CARD_INPUT_VOLUME_CONTROLS = ("Capture", "Mic", "Line", "ADC")


def sound_card_alsa_input_volume(device_info):
    if not isinstance(device_info, dict):
        return None, ""
    card = str(device_info.get("alsa_card") or "").strip()
    if not card or not shutil.which("amixer"):
        return None, ""
    controls = list(SOUND_CARD_INPUT_VOLUME_CONTROLS)
    try:
        result = subprocess.run(
            ["amixer", "-c", card, "scontrols"],
            capture_output=True, text=True, timeout=3, check=False,
        )
        discovered = re.findall(r"Simple mixer control '([^']+)'", result.stdout or "")
        controls.extend(control for control in discovered if control not in controls)
    except Exception:
        pass
    for control in controls:
        try:
            result = subprocess.run(
                ["amixer", "-c", card, "sget", control],
                capture_output=True, text=True, timeout=3, check=False,
            )
        except Exception:
            continue
        if result.returncode != 0:
            continue
        output = result.stdout or ""
        capabilities = re.search(r"Capabilities:\s*([^\n]+)", output, re.IGNORECASE)
        if not capabilities or not re.search(r"(?:cvolume|Capture channels)", capabilities.group(1) + output, re.IGNORECASE):
            continue
        percentages = [int(value) for value in re.findall(r"\[(\d{1,3})%\]", output)]
        if percentages:
            return max(0, min(100, round(sum(percentages) / len(percentages)))), control
    return None, ""


def sound_card_alsa_store(card=None):
    if not shutil.which("alsactl"):
        raise ValueError("ALSA settings cannot be saved because alsactl is unavailable.")
    command = ["alsactl", "store"]
    if card is not None and str(card).strip():
        command.append(str(card).strip())
    result = subprocess.run(command, capture_output=True, text=True, timeout=5, check=False)
    if result.returncode != 0:
        raise ValueError((result.stderr or result.stdout or "Unable to save ALSA mixer settings.").strip())

def sound_card_set_alsa_input_volume(device_info, value):
    volume = max(0, min(100, int(value)))
    _current, control = sound_card_alsa_input_volume(device_info)
    if not control:
        raise ValueError("This audio input does not expose a system capture-volume control.")
    card = str(device_info.get("alsa_card") or "").strip()
    result = subprocess.run(
        ["amixer", "-c", card, "sset", control, f"{volume}%", "unmute", "cap"],
        capture_output=True, text=True, timeout=3, check=False,
    )
    if result.returncode != 0:
        raise ValueError((result.stderr or result.stdout or "Unable to change the system input level.").strip())
    sound_card_alsa_store(card)
    return volume


def sound_card_outputs(probe=False):
    """Return local playback devices, including a best-effort connected state."""
    if os.name != "nt":
        alsa_outputs = sound_card_alsa_outputs(probe=probe)
        if alsa_outputs:
            return alsa_outputs
    try:
        import miniaudio
        raw_devices = miniaudio.Devices().get_playbacks()
    except Exception:
        return []
    outputs = []
    for item in raw_devices:
        device_id = item.get("id")
        output = {
            "token": sound_card_device_token(device_id),
            "name": str(item.get("name") or "Audio output").strip() or "Audio output",
            "device_id": device_id,
            "backend": "miniaudio",
            "available": True,
        }
        outputs.append(output)
    return outputs


def sound_card_inputs():
    if os.name == "nt" or not shutil.which("arecord"):
        return []
    try:
        result = subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=4, check=False)
    except Exception:
        return []
    devices = []
    pattern = re.compile(r"^card\s+(\d+):\s*([^,]+),\s*device\s+(\d+):\s*([^,]+)", re.IGNORECASE)
    for line in (result.stdout or "").splitlines():
        match = pattern.match(line.strip())
        if not match:
            continue
        card_index, card_key, device_index, _device_key = match.groups()
        card_key = card_key.strip()
        token = sound_card_device_token(f"alsa-input:{card_key}:{device_index}")
        devices.append({
            "token": token,
            "name": f"{card_key} input {device_index}",
            "device_id": f"plughw:{card_index},{device_index}",
            "alsa_card": card_index,
            "available": True,
        })
    return devices


def sound_card_alsa_jack_available(device):
    match = re.search(r"(?:plughw|hw):(\d+)", str(device or ""))
    if not match or not shutil.which("amixer"):
        return True
    card = match.group(1)
    try:
        controls = subprocess.run(["amixer", "-c", card, "controls"], capture_output=True, text=True, timeout=2, check=False)
    except Exception:
        return True
    names = [name for name in re.findall(r"name='([^']*(?:Jack|jack)[^']*)'", controls.stdout or "") if re.search(r"mic|line", name, re.IGNORECASE)]
    if not names:
        return True
    states = []
    for name in names:
        try:
            result = subprocess.run(["amixer", "-c", card, "sget", name], capture_output=True, text=True, timeout=2, check=False)
        except Exception:
            continue
        if result.returncode == 0:
            states.extend(value.lower() for value in re.findall(r"\[(on|off|connected|disconnected)\]", result.stdout or ""))
    if not states:
        return True
    return any(value in {"on", "connected"} for value in states)


def sound_card_resolve_device(token, name="", probe=False):
    devices = sound_card_outputs(probe=probe)
    wanted_token = str(token or "").strip()
    wanted_name = str(name or "").strip()
    for device in devices:
        if wanted_token and device["token"] == wanted_token:
            return device
    matches = [device for device in devices if wanted_name and device["name"] == wanted_name]
    return matches[0] if len(matches) == 1 else None


def sound_card_rows_for_targets(targets, *, exact=False):
    rows = [row for row in sound_card_rows() if str(row.get("direction") or "output").lower() == "output"]
    selected = {str(value or "").strip().lower() for value in targets or []}
    if exact:
        return [row for row in rows if f"output-{row['id']}" in selected]
    if not selected or selected & {"0", "all"}:
        return rows
    return [
        row for row in rows
        if str(row.get("id") or "").lower() in selected
        or f"output-{row.get('id')}".lower() in selected
        or str(row.get("device_name") or "").strip().lower() in selected
    ]


def sound_card_endpoint_count():
    try:
        return len(sound_card_rows())
    except Exception as exc:
        log(f"sound card endpoint count error: {exc}")
        return 0


def get_sound_card_endpoint_status():
    """Return saved outputs without touching the host audio subsystem.

    LIST_ENDPOINTS is used to render the whole endpoint manager and must remain
    fast even when an ALSA/PulseAudio/WASAPI backend or a disconnected device
    blocks during discovery. Connectivity is intentionally checked only in the
    Sound card form and when a broadcast opens the selected output.
    """
    endpoints = []
    if not sound_system_is_enabled():
        return {
            "module": SOUND_CARD_MODULE,
            "display_name": SOUND_CARD_NAME,
            "name": SOUND_CARD_NAME,
            "description": SOUND_CARD_DESCRIPTION,
            "input_type": "Input+Output",
            "system_builtin": True,
            "enabled": False,
            "loaded": True,
            "trusted": True,
            "can_load": True,
            "input_capable": False,
            "output_capable": True,
            "endpoints": [],
        }
    for row in sound_card_rows():
        direction = str(row.get("direction") or "output").strip().lower()
        endpoints.append({
            "id": f"{direction}-{row.get('id')}",
            "name": str(row.get("device_name") or f"Sound card {row.get('id')}"),
            "address": "",
            "model": "Local audio input (Sound card)" if direction == "input" else "Local audio output (Sound card)",
            "status": "",
            "type": SOUND_CARD_NAME,
            "direction": "Input" if direction == "input" else "Output",
            "input_type": "Input" if direction == "input" else "Output",
            "output_capable": direction != "input",
            "input_capable": direction == "input",
            "bell_capable": direction != "input",
            "available": True,
            "capabilities": ["input", "livepage"] if direction == "input" else ["output", "bells"],
        })
    return {
        "module": SOUND_CARD_MODULE,
        "display_name": SOUND_CARD_NAME,
        "name": SOUND_CARD_NAME,
        "description": SOUND_CARD_DESCRIPTION,
        "input_type": "Input+Output",
        "system_builtin": True,
        "enabled": True,
        "loaded": True,
        "trusted": True,
        "can_load": True,
        "input_capable": True,
        "output_capable": True,
        "endpoints": endpoints,
    }


def service_monitor_list_kuma_monitors(base_url, api_key, timeout=10):
    metrics_text = service_monitor_fetch_kuma_metrics(base_url, api_key, timeout=timeout)
    return sorted(service_monitor_parse_kuma_status(metrics_text).keys(), key=lambda name: name.lower())


def service_monitor_probe_kuma(base_url, api_key, monitor_name):
    monitor_name = str(monitor_name or "").strip()
    if not monitor_name:
        return False, "No monitor selected", False
    try:
        metrics_text = service_monitor_fetch_kuma_metrics(base_url, api_key)
    except Exception:
        return False, "Uptime Kuma is down", True
    statuses = service_monitor_parse_kuma_status(metrics_text)
    if monitor_name not in statuses:
        return False, "Monitor not found in Uptime Kuma", False
    if statuses[monitor_name]:
        return True, "Uptime Kuma reports the monitor is up", False
    return False, "Uptime Kuma reports the monitor is down", False


def service_monitor_check_row(row):
    """Run the configured probe for a monitor row.

    Returns (is_up, detail, down_state) where down_state is the last_state to use
    when the probe fails ("offline" normally, "kuma_down" when Uptime Kuma itself
    is unreachable).
    """
    monitor_type = str(row.get("monitor_type") or "ping").strip().lower()
    interval = int(row.get("check_interval") or SERVICE_MONITOR_DEFAULT_INTERVAL)
    probe_timeout = max(3, min(interval - 1, 30)) if interval > 4 else 4
    if monitor_type == "ping":
        is_up, detail = service_monitor_probe_ping(row.get("host"), probe_timeout)
        return is_up, detail, "offline"
    if monitor_type == "tcp":
        is_up, detail = service_monitor_probe_tcp(row.get("host"), row.get("port"), probe_timeout)
        return is_up, detail, "offline"
    if monitor_type == "http":
        fail_tokens = service_monitor_parse_fail_codes(row.get("http_fail_codes")) or SERVICE_MONITOR_HTTP_DEFAULT_FAIL
        is_up, detail = service_monitor_probe_http(row.get("http_url"), fail_tokens, probe_timeout)
        return is_up, detail, "offline"
    if monitor_type == "sip":
        is_up, detail = service_monitor_probe_sip(row.get("host"), row.get("port") or 5060, probe_timeout)
        return is_up, detail, "offline"
    if monitor_type == "uptimekuma":
        is_up, detail, server_down = service_monitor_probe_kuma(
            row.get("uk_base_url"), row.get("uk_api_key"), row.get("uk_monitor")
        )
        return is_up, detail, ("kuma_down" if server_down else "offline")
    return False, "Unknown monitor type", "offline"


SERVICE_MONITOR_DRAFT_TABLE = "servicemonitor_drafts"


def ensure_servicemonitor_draft_schema():
    conn = get_dict_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE TABLE IF NOT EXISTS `{SERVICE_MONITOR_DRAFT_TABLE}` ("
                "`token` VARCHAR(64) NOT NULL, "
                "`data` LONGTEXT DEFAULT NULL, "
                "`updated_at` DATETIME DEFAULT NULL, "
                "PRIMARY KEY (`token`)"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci"
            )
        conn.commit()
    finally:
        conn.close()


def service_monitor_load_draft(token):
    ensure_servicemonitor_draft_schema()
    rows = sip_query_all(
        f"SELECT `data` FROM `{SERVICE_MONITOR_DRAFT_TABLE}` WHERE token=%s LIMIT 1",
        (token,),
    )
    if not rows:
        return None
    try:
        return json.loads(rows[0].get("data") or "{}")
    except (TypeError, ValueError):
        return {}


def service_monitor_save_draft(token, data):
    ensure_servicemonitor_draft_schema()
    payload = json.dumps(data or {})
    sip_execute(
        f"INSERT INTO `{SERVICE_MONITOR_DRAFT_TABLE}` (`token`, `data`, `updated_at`) VALUES (%s,%s,%s) "
        f"ON DUPLICATE KEY UPDATE `data`=VALUES(`data`), `updated_at`=VALUES(`updated_at`)",
        (token, payload, datetime.now()),
    )


def service_monitor_delete_draft(token):
    try:
        ensure_servicemonitor_draft_schema()
        sip_execute(f"DELETE FROM `{SERVICE_MONITOR_DRAFT_TABLE}` WHERE token=%s", (token,))
        sip_execute(
            f"DELETE FROM `{SERVICE_MONITOR_DRAFT_TABLE}` WHERE `updated_at` IS NOT NULL AND `updated_at` < %s",
            (datetime.now() - _timedelta(days=1),),
        )
    except Exception as exc:
        log(f"service monitor draft cleanup error: {exc}")


def http_request_endpoint_count():
    try:
        return len(http_request_rows())
    except Exception as exc:
        log(f"http request endpoint count error: {exc}")
        return 0


def http_request_probe_status(mode, url):
    try:
        parts = urllib.parse.urlsplit(http_request_media_sections(url, {}))
        host = parts.hostname
        if parts.scheme not in {"http", "https"} or not host:
            return "Unchecked (HTTP URL required)", "unchecked"
        try:
            ipaddress.ip_address(host)
        except ValueError:
            host = host.encode("idna").decode("ascii")
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", host):
                return "Unchecked (valid host required)", "unchecked"
        if mode == "ping":
            online, _detail = service_monitor_probe_ping(host, 1, count=1)
            return ("Online", "online") if online else ("Offline (no ping reply)", "offline")

        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        if "${" in target:
            target = "*"
        connection_type = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        connection = connection_type(host, parts.port, timeout=2)
        try:
            connection.request("OPTIONS", target)
            with connection.getresponse() as response:
                status = response.status
        finally:
            connection.close()
        state = "online" if 200 <= status < 300 else "offline"
        return f"{state.title()} (HTTP {status})", state
    except (ValueError, OSError, http.client.HTTPException):
        return "Offline (status check failed)", "offline"


class HttpRequestStatusChecks:
    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="http-status")
        self.lock = threading.Lock()
        self.checks = {}
        self.in_flight = set()

    def statuses(self, rows):
        active = {
            row["id"]: (row["status_check"], str(row.get("url") or ""))
            for row in rows if row.get("status_check") in {"ping", "options"}
        }
        statuses = {}
        pending = {}
        now = time.monotonic()
        with self.lock:
            self.in_flight = {future for future in self.in_flight if not future.done()}
            self.checks = {key: check for key, check in self.checks.items() if active.get(key) == check[0]}
            oldest_first = sorted(active, key=lambda key: self.checks[key][2] if key in self.checks else 0)
            for key in oldest_first:
                config = active[key]
                check = self.checks.get(key)
                status = ("Checking…", "unchecked")
                if check:
                    _, future, started, previous = check
                    status = future.result() if future.done() else previous
                if (not check or (future.done() and now - started >= 30)) and len(self.in_flight) < 8:
                    future = self.pool.submit(http_request_probe_status, *config)
                    self.in_flight.add(future)
                    self.checks[key] = (config, future, now, status)
                if key in self.checks and status[1] == "unchecked":
                    pending[key] = self.checks[key][1]
                statuses[key] = status
        if pending:
            wait(pending.values(), timeout=0.25)
            statuses.update({key: future.result() for key, future in pending.items() if future.done()})
        return statuses


http_request_status_checks = HttpRequestStatusChecks()


def get_http_request_endpoint_status():
    rows = http_request_rows()
    statuses = http_request_status_checks.statuses(rows)
    endpoints = []
    for row in rows:
        row_id = row.get("id")
        method = http_request_clean_method(row.get("method") or "POST")
        status, state = statuses.get(row_id, ("", "disabled"))
        endpoints.append(
            {
                "id": f"request-{row_id}",
                "name": str(row.get("name") or f"HTTP Request {row_id}"),
                "address": "" if row.get("template_id") else str(row.get("url") or ""),
                "model": "",
                "template_name": row.get("template_name") or "",
                "status": status,
                "status_state": state,
                "type": f"{method} Request",
                "direction": "Output",
                "input_type": "Output",
                "output_capable": True,
                "bell_capable": False,
                "available": True,
                "capabilities": ["output"],
            }
        )
    return {
        "module": HTTP_REQUEST_MODULE,
        "display_name": HTTP_REQUEST_NAME,
        "name": HTTP_REQUEST_NAME,
        "description": HTTP_REQUEST_DESCRIPTION,
        "input_type": "Output",
        "system_builtin": True,
        "enabled": True,
        "loaded": True,
        "trusted": True,
        "can_load": True,
        "input_capable": False,
        "output_capable": True,
        "endpoints": endpoints,
    }


def multicast_rtp_endpoint_count():
    try:
        return len(multicast_rtp_rows())
    except Exception as exc:
        log(f"multicast rtp endpoint count error: {exc}")
        return 0


def get_multicast_rtp_endpoint_status():
    endpoints = []
    for row in multicast_rtp_rows():
        row_id = row.get("id")
        address = str(row.get("address") or "").strip()
        port = int(row.get("port") or 0)
        direction = str(row.get("direction") or "output").strip().lower()
        if direction == "input":
            endpoints.append({
                "id": f"input-{row_id}", "name": str(row.get("name") or f"Multicast RTP {row_id}"),
                "address": f"{address}:{port}" if address and port else address, "model": "",
                "status": "", "type": "Multicast Line-in", "direction": "Input", "input_type": "Input",
                "output_capable": False, "input_capable": True, "bell_capable": False,
                "available": True, "capabilities": ["input", "livepage"],
            })
            continue
        codec = multicast_rtp_clean_codec(row.get("codec") or "PCMU")
        payload_type = multicast_rtp_clean_payload_type(row.get("payload_type"), codec)
        packet_ms = multicast_rtp_clean_packet_ms(row.get("packet_ms") or MULTICAST_RTP_DEFAULT_PACKET_MS)
        endpoints.append(
            {
                "id": f"stream-{row_id}",
                "name": str(row.get("name") or f"Multicast RTP {row_id}"),
                "address": f"{address}:{port}" if address and port else address,
                "model": "",
                "status": "",
                "type": f"{multicast_rtp_codec_label(codec)} Stream",
                "direction": "Output",
                "input_type": "Output",
                "output_capable": True,
                "bell_capable": True,
                "available": True,
                "payload_type": payload_type,
                "packet_ms": packet_ms,
                "capabilities": ["output", "bells"],
            }
        )
    return {
        "module": MULTICAST_RTP_MODULE,
        "display_name": MULTICAST_RTP_NAME,
        "name": MULTICAST_RTP_NAME,
        "description": MULTICAST_RTP_DESCRIPTION,
        "input_type": "Input+Output",
        "system_builtin": True,
        "enabled": True,
        "loaded": True,
        "trusted": True,
        "can_load": True,
        "input_capable": True,
        "output_capable": True,
        "endpoints": endpoints,
    }


def migrate_sip_extensions(cur):
    table = f"`{SIP_DIALPLAN_TABLE}`"
    cur.execute(f"SHOW INDEX FROM {table}")
    unique = {}
    for index in cur.fetchall():
        if not index["Non_unique"]:
            unique.setdefault(index["Key_name"], []).append(index["Column_name"])
    for name, columns in unique.items():
        if name != "PRIMARY" and columns == ["extension"]:
            escaped = name.replace("`", "``")
            cur.execute(f"ALTER TABLE {table} DROP INDEX `{escaped}`")
    if "partition_extension_priority" in unique:
        return
    cur.execute(f"SELECT id,extension,partition_id,priority FROM {table} ORDER BY id")
    rows = cur.fetchall()
    reserved = {}
    for row in rows:
        key = (row["partition_id"], str(row["extension"] or "").replace("%23", "#").strip())
        row["key"] = key
        reserved.setdefault(key, set()).add(row["priority"])
    seen = set()
    for row in rows:
        key = row["key"]
        priority = row["priority"]
        if (key, priority) in seen:
            priority = min(reserved[key]) - 1
            reserved[key].add(priority)
        seen.add((key, priority))
        if priority != row["priority"] or key[1] != row["extension"]:
            cur.execute(f"UPDATE {table} SET extension=%s,priority=%s WHERE id=%s", (key[1], priority, row["id"]))
    cur.execute(f"ALTER TABLE {table} ADD UNIQUE KEY partition_extension_priority (partition_id,extension,priority)")


def ensure_siptrunks_schema():
    conn = get_dict_db_connection()
    try:
        with conn.cursor() as cur:
            lock = "ops-sip-schema-" + hashlib.sha256((DB_NAME or "").encode()).hexdigest()[:32]
            cur.execute("SELECT GET_LOCK(%s, 30) AS acquired", (lock,))
            if cur.fetchone()["acquired"] != 1:
                raise RuntimeError("Timed out waiting for SIP schema migration")
            transparent.ensure_schema(cur)
            sip_routes.ensure_schema(cur)
            cur.execute(
                f"CREATE TABLE IF NOT EXISTS `{SIP_TRUNK_TABLE}` ("
                "`id` INT NOT NULL AUTO_INCREMENT, "
                "`status` VARCHAR(255) NOT NULL DEFAULT 'Offline', "
                "`auth` VARCHAR(32) NOT NULL DEFAULT 'IP', "
                "`trunk_type` VARCHAR(32) NOT NULL DEFAULT 'IP', "
                "`name` VARCHAR(255) NOT NULL DEFAULT '', "
                "`username` VARCHAR(255) DEFAULT NULL, "
                "`password` VARCHAR(255) DEFAULT NULL, "
                "`ipaddr` VARCHAR(255) NOT NULL DEFAULT '0.0.0.0', "
                "`holdbehavior` VARCHAR(32) NOT NULL DEFAULT 'passrtp', "
                "`callerid_number` VARCHAR(100) NOT NULL DEFAULT '', "
                "`callerid_name` VARCHAR(255) NOT NULL DEFAULT '', "
                "`servers_json` LONGTEXT DEFAULT NULL, "
                "`outbound_nat` VARCHAR(16) NOT NULL DEFAULT 'auto', "
                "`connected_server` VARCHAR(255) NOT NULL DEFAULT '', "
                "`connected_transport` VARCHAR(16) NOT NULL DEFAULT '', "
                "PRIMARY KEY (`id`)"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci"
            )
            cur.execute(
                f"CREATE TABLE IF NOT EXISTS `{SIP_DIALPLAN_TABLE}` ("
                "`id` INT NOT NULL AUTO_INCREMENT, "
                "`name` VARCHAR(255) NOT NULL DEFAULT '', "
                "`extension` VARCHAR(100) NOT NULL DEFAULT '', "
                "`group` VARCHAR(255) DEFAULT NULL, "
                "`trigger` VARCHAR(2048) NOT NULL DEFAULT 'page', "
                "`passcode` VARCHAR(64) DEFAULT NULL, "
                "PRIMARY KEY (`id`), KEY `extension_idx` (`extension`)"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci"
            )
            cur.execute(
                f"CREATE TABLE IF NOT EXISTS `{SIP_OUTPUT_TABLE}` ("
                "`id` INT NOT NULL AUTO_INCREMENT, "
                "`name` VARCHAR(255) NOT NULL DEFAULT '', "
                "`trunk_id` INT NOT NULL, "
                "`number` VARCHAR(255) NOT NULL DEFAULT '', "
                "`cid_number` VARCHAR(100) NOT NULL DEFAULT '', "
                "`cnam_name` VARCHAR(255) NOT NULL DEFAULT '', "
                "`allow_cid_override` TINYINT(1) NOT NULL DEFAULT 0, "
                "`allow_cnam_override` TINYINT(1) NOT NULL DEFAULT 0, "
                "`mode` VARCHAR(16) NOT NULL DEFAULT 'page', "
                "`simple_template` TEXT DEFAULT NULL, "
                "`simple_markdown` TINYINT(1) NOT NULL DEFAULT 0, "
                "`simple_multiline` TINYINT(1) NOT NULL DEFAULT 0, "
                "`amd_enabled` TINYINT(1) NOT NULL DEFAULT 0, "
                "`amd_action` VARCHAR(16) NOT NULL DEFAULT 'hangup', "
                "`amd_retry_limit` INT NOT NULL DEFAULT 0, "
                "`message_audience` VARCHAR(16) NOT NULL DEFAULT 'internal', "
                "`announcement_prompt` VARCHAR(320) NOT NULL DEFAULT '', "
                "`announcement_prompt_high` VARCHAR(320) NOT NULL DEFAULT '', "
                "`announcement_prompt_emergency` VARCHAR(320) NOT NULL DEFAULT '', "
                "`replay_prompt` VARCHAR(320) NOT NULL DEFAULT '', "
                "`announcement_delay` INT NOT NULL DEFAULT 3, "
                "`answer_delay` INT NOT NULL DEFAULT 1, "
                "`amd_retry_delay` INT NOT NULL DEFAULT 5, "
                "`answer_timeout` INT NOT NULL DEFAULT 45, "
                "`answer_timeout_retry_limit` INT NOT NULL DEFAULT 0, "
                "`answer_timeout_retry_delay` INT NOT NULL DEFAULT 5, "
                "`alert_info_mode` VARCHAR(32) NOT NULL DEFAULT '', "
                "`alert_info_value` VARCHAR(255) NOT NULL DEFAULT '', "
                "`headers_json` LONGTEXT DEFAULT NULL, "
                "PRIMARY KEY (`id`), KEY `trunk_idx` (`trunk_id`)"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci"
            )
            cur.execute(f"SHOW COLUMNS FROM `{SIP_TRUNK_TABLE}`")
            trunk_columns = {row["Field"]: row for row in cur.fetchall()}
            trunk_additions = {
                "prov_sip_target": "prov_sip_target VARCHAR(32) NULL",
                "prov_sync_due": "prov_sync_due BIGINT NULL",
                "prov_peer": "prov_peer VARCHAR(45) NULL",
                "prov_sync_user": "prov_sync_user VARCHAR(255) NULL",
                "prov_slot": "prov_slot INT NULL",
                "prov_audio": "prov_audio TEXT NULL",
                "prov_template": "prov_template VARCHAR(160) NULL",
                "prov_root": "prov_root TEXT NULL",
                "prov_rotate_after": "prov_rotate_after BIGINT NULL",
                "prov_grace_until": "prov_grace_until BIGINT NULL",
                "prov_grace": "prov_grace TEXT NULL",
                "prov_push": "prov_push CHAR(32) NULL",
                "prov_token": "prov_token CHAR(32) NULL UNIQUE",
                "prov_mac": "prov_mac CHAR(12) NULL UNIQUE",
                "prov_config": "prov_config TEXT NULL",
                "prov_parent": "prov_parent INT NULL",
                "prov_port": "prov_port TINYINT UNSIGNED NULL",
                "prov_key_codes": "prov_key_codes TEXT NULL",
                "direct_media": "direct_media TINYINT(1) NOT NULL DEFAULT 0",
                "partition_ids": "partition_ids TEXT NULL",
                "device_kind": "device_kind VARCHAR(24) NOT NULL DEFAULT 'speaker'",
                "speaker_delay": "speaker_delay TINYINT UNSIGNED NULL",
                "answer_method": "answer_method VARCHAR(32) NOT NULL DEFAULT ''",
                "mute_mic": "mute_mic TINYINT NOT NULL DEFAULT 0",
                "status": "`status` VARCHAR(255) NOT NULL DEFAULT 'Offline'",
                "auth": "`auth` VARCHAR(32) NOT NULL DEFAULT 'IP'",
                "trunk_type": "`trunk_type` VARCHAR(32) NOT NULL DEFAULT 'IP'",
                "name": "`name` VARCHAR(255) NOT NULL DEFAULT ''",
                "username": "`username` VARCHAR(255) DEFAULT NULL",
                "password": "`password` VARCHAR(255) DEFAULT NULL",
                "ipaddr": "`ipaddr` VARCHAR(255) NOT NULL DEFAULT '0.0.0.0'",
                "holdbehavior": "`holdbehavior` VARCHAR(32) NOT NULL DEFAULT 'passrtp'",
                "callerid_number": "`callerid_number` VARCHAR(100) NOT NULL DEFAULT ''",
                "callerid_name": "`callerid_name` VARCHAR(255) NOT NULL DEFAULT ''",
                "servers_json": "`servers_json` LONGTEXT DEFAULT NULL",
                "outbound_nat": "`outbound_nat` VARCHAR(16) NOT NULL DEFAULT 'auto'",
                "connected_server": "`connected_server` VARCHAR(255) NOT NULL DEFAULT ''",
                "connected_transport": "`connected_transport` VARCHAR(16) NOT NULL DEFAULT ''",
            }
            for column, sql in trunk_additions.items():
                if column not in trunk_columns:
                    cur.execute(f"ALTER TABLE `{SIP_TRUNK_TABLE}` ADD COLUMN {sql}")
            cur.execute(f"SHOW INDEX FROM `{SIP_TRUNK_TABLE}` WHERE Key_name='prov_parent_port'")
            if not cur.fetchone():
                cur.execute(f"ALTER TABLE `{SIP_TRUNK_TABLE}` ADD UNIQUE KEY prov_parent_port (prov_parent,prov_port)")
            cur.execute("UPDATE `sip-trunks` SET prov_rotate_after=UNIX_TIMESTAMP()+86400 "
                        "WHERE prov_token IS NOT NULL AND password IS NOT NULL AND prov_rotate_after IS NULL")
            if "prov_template" not in trunk_columns:
                cur.execute("UPDATE `sip-trunks` SET device_kind='phone',prov_template='prov_polycom_vvx' WHERE device_kind='vvx'")
            if str(trunk_columns.get("direct_media", {}).get("Default")) != "1":
                cur.execute(f"ALTER TABLE `{SIP_TRUNK_TABLE}` ALTER COLUMN direct_media SET DEFAULT 1")
            for column in ("auth", "trunk_type"):
                current = trunk_columns.get(column)
                if current and str(current["Type"]).lower() != "varchar(32)":
                    cur.execute(f"ALTER TABLE `{SIP_TRUNK_TABLE}` MODIFY COLUMN `{column}` VARCHAR(32) NOT NULL DEFAULT 'IP'")
            try:
                cur.execute(
                    f"UPDATE `{SIP_TRUNK_TABLE}` SET trunk_type=%s "
                    f"WHERE (trunk_type IS NULL OR trunk_type='') AND auth='IP'",
                    (SIP_TRUNK_TYPE_IP,),
                )
                cur.execute(
                    f"UPDATE `{SIP_TRUNK_TABLE}` SET trunk_type=%s "
                    f"WHERE (trunk_type IS NULL OR trunk_type='') AND auth='USERPASS'",
                    (SIP_TRUNK_TYPE_INBOUND_AUTH,),
                )
                cur.execute(
                    f"UPDATE `{SIP_TRUNK_TABLE}` SET auth='OUTBOUND', trunk_type=%s "
                    f"WHERE COALESCE(servers_json,'')<>'' AND "
                    f"(auth IS NULL OR auth='' OR auth='IP' OR auth='USERPASS' OR trunk_type IS NULL OR trunk_type='' OR trunk_type='IP' OR trunk_type='USERPASS')",
                    (SIP_TRUNK_TYPE_OUTBOUND_AUTH,),
                )
            except Exception:
                pass
            dialplan_columns = sip_table_columns(cur, SIP_DIALPLAN_TABLE)
            cur.execute("CREATE TABLE IF NOT EXISTS sip_partitions (id INT AUTO_INCREMENT PRIMARY KEY, name VARCHAR(100) NOT NULL UNIQUE) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
            cur.execute("INSERT IGNORE INTO sip_partitions (id,name) VALUES (1,'Default')")
            if freepbx.enabled():
                cur.execute("INSERT IGNORE INTO sip_partitions (name) VALUES (%s)", (freepbx.PARTITION,))
            if "passocde" in dialplan_columns and "passcode" not in dialplan_columns:
                cur.execute(f"ALTER TABLE `{SIP_DIALPLAN_TABLE}` CHANGE COLUMN passocde passcode VARCHAR(64) DEFAULT NULL")
                dialplan_columns.add("passcode")
            dialplan_additions = {
                "partition_id": "partition_id INT NOT NULL DEFAULT 1",
                "priority": "priority INT NOT NULL DEFAULT 0",
                "speaker_id": "speaker_id INT NULL UNIQUE",
                "intercom_only": "intercom_only TINYINT(1) NOT NULL DEFAULT 0",
                "parent_id": "parent_id INT NULL",
                "name": "`name` VARCHAR(255) NOT NULL DEFAULT ''",
                "extension": "`extension` VARCHAR(100) NOT NULL DEFAULT ''",
                "group": "`group` VARCHAR(255) DEFAULT NULL",
                "trigger": "`trigger` VARCHAR(2048) NOT NULL DEFAULT 'page'",
                "passcode": "`passcode` VARCHAR(64) DEFAULT NULL",
            }
            for column, sql in dialplan_additions.items():
                if column not in dialplan_columns:
                    cur.execute(f"ALTER TABLE `{SIP_DIALPLAN_TABLE}` ADD COLUMN {sql}")
            migrate_sip_extensions(cur)
            cur.execute(f"SHOW COLUMNS FROM `{SIP_DIALPLAN_TABLE}` LIKE 'trigger'")
            trigger_column = cur.fetchone()
            if trigger_column and str(trigger_column.get("Type") or "").lower() != "varchar(2048)":
                cur.execute(
                    f"ALTER TABLE `{SIP_DIALPLAN_TABLE}` MODIFY `trigger` "
                    "VARCHAR(2048) NOT NULL DEFAULT 'page'"
                )
            output_columns = sip_table_columns(cur, SIP_OUTPUT_TABLE)
            output_additions = {
                "simple_template": "`simple_template` TEXT DEFAULT NULL",
                "simple_markdown": "`simple_markdown` TINYINT(1) NOT NULL DEFAULT 0",
                "simple_multiline": "`simple_multiline` TINYINT(1) NOT NULL DEFAULT 0",
                "name": "`name` VARCHAR(255) NOT NULL DEFAULT ''",
                "trunk_id": "`trunk_id` INT NOT NULL DEFAULT 0",
                "number": "`number` VARCHAR(255) NOT NULL DEFAULT ''",
                "cid_number": "`cid_number` VARCHAR(100) NOT NULL DEFAULT ''",
                "cnam_name": "`cnam_name` VARCHAR(255) NOT NULL DEFAULT ''",
                "allow_cid_override": "`allow_cid_override` TINYINT(1) NOT NULL DEFAULT 0",
                "allow_cnam_override": "`allow_cnam_override` TINYINT(1) NOT NULL DEFAULT 0",
                "mode": "`mode` VARCHAR(16) NOT NULL DEFAULT 'page'",
                "amd_enabled": "`amd_enabled` TINYINT(1) NOT NULL DEFAULT 0",
                "amd_action": "`amd_action` VARCHAR(16) NOT NULL DEFAULT 'hangup'",
                "amd_retry_limit": "`amd_retry_limit` INT NOT NULL DEFAULT 0",
                "message_audience": "`message_audience` VARCHAR(16) NOT NULL DEFAULT 'internal'",
                "announcement_prompt": "`announcement_prompt` VARCHAR(320) NOT NULL DEFAULT '',",
                "announcement_prompt_high": "`announcement_prompt_high` VARCHAR(320) NOT NULL DEFAULT ''",
                "announcement_prompt_emergency": "`announcement_prompt_emergency` VARCHAR(320) NOT NULL DEFAULT ''",
                "replay_prompt": "`replay_prompt` VARCHAR(320) NOT NULL DEFAULT ''",
                "announcement_delay": "`announcement_delay` INT NOT NULL DEFAULT 3",
                "answer_delay": "`answer_delay` INT NOT NULL DEFAULT 1",
                "amd_retry_delay": "`amd_retry_delay` INT NOT NULL DEFAULT 5",
                "answer_timeout": "`answer_timeout` INT NOT NULL DEFAULT 45",
                "answer_timeout_retry_limit": "`answer_timeout_retry_limit` INT NOT NULL DEFAULT 0",
                "answer_timeout_retry_delay": "`answer_timeout_retry_delay` INT NOT NULL DEFAULT 5",
                "alert_info_mode": "`alert_info_mode` VARCHAR(32) NOT NULL DEFAULT ''",
                "alert_info_value": "`alert_info_value` VARCHAR(255) NOT NULL DEFAULT ''",
                "headers_json": "`headers_json` LONGTEXT DEFAULT NULL",
            }
            for column, sql in output_additions.items():
                if column not in output_columns:
                    cur.execute(f"ALTER TABLE `{SIP_OUTPUT_TABLE}` ADD COLUMN {sql}")
        conn.commit()
    finally:
        conn.close()


def siptrunks_status_label(row):
    raw = str(row.get("status") or "").strip()
    if not raw:
        return "Offline"
    if siptrunks_is_outbound_row(row):
        connected_server = str(row.get("connected_server") or "").strip()
        if connected_server and raw.lower().startswith("online") and connected_server.lower() not in raw.lower():
            return f"{raw} ({connected_server})"
        return raw
    auth_type = str(row.get("auth") or "").upper()
    if auth_type == "USERPASS" and "," in raw and not raw.lower().startswith(("online", "offline")):
        ipaddr, user_agent = raw.split(",", 1)
        detail = " ".join(part for part in (ipaddr.strip(), user_agent.strip().strip("'\"")) if part)
        return f"Online ({detail})" if detail else "Online"
    if "," not in raw:
        return raw
    state, detail = raw.split(",", 1)
    state = state.strip() or "Online"
    detail = detail.strip().strip("'\"")
    return f"{state} ({detail})" if detail else state


def siptrunks_row_type(row):
    if siptrunks_is_outbound_row(row):
        return "Outbound-Authenticated SIP Trunk"
    trunk_type = str(row.get("trunk_type") or "").upper()
    auth_type = str(row.get("auth") or "").upper()
    if trunk_type == SIP_TRUNK_TYPE_INBOUND_AUTH or auth_type == "USERPASS":
        return "Inbound-Authenticated SIP Trunk"
    return "Basic SIP Trunk (IP)"


def siptrunks_row_name(row):
    name = str(row.get("name") or row.get("username") or row.get("ipaddr") or f"SIP Trunk {row.get('id')}")
    trunk_type = str(row.get("trunk_type") or "").upper()
    auth_type = str(row.get("auth") or "").upper()
    ipaddr = str(row.get("ipaddr") or "").strip()
    is_ip_trunk = (trunk_type == SIP_TRUNK_TYPE_IP or auth_type == "IP") and auth_type != "USERPASS" and trunk_type != SIP_TRUNK_TYPE_INBOUND_AUTH
    if is_ip_trunk and ipaddr:
        return f"{name} ({ipaddr})"
    return name


def sip_output_row_name(row):
    name = str(row.get("name") or row.get("number") or f"SIP Number {row.get('id')}")
    number = str(row.get("number") or "").strip()
    return f"{name} ({number})" if number and number not in name else name


def sip_output_row_type(row):
    return "SIP Telephone Number" if str(row.get("mode") or "").strip().lower() == SIP_OUTPUT_MODE_TELEPHONE else "SIP Page Number"


def siptrunks_is_outbound_row(row):
    auth_type = str(row.get("auth") or "").upper()
    trunk_type = str(row.get("trunk_type") or "").upper()
    if trunk_type == SIP_TRUNK_TYPE_OUTBOUND_AUTH or auth_type == "OUTBOUND":
        return True
    return bool(sip_parse_json_list(row.get("servers_json")))


def sip_parse_json_object(raw, default=None):
    if raw in (None, ""):
        return {} if default is None else default
    if isinstance(raw, dict):
        return dict(raw)
    try:
        decoded = json.loads(raw)
    except Exception:
        return {} if default is None else default
    return decoded if isinstance(decoded, dict) else ({} if default is None else default)


def sip_parse_json_list(raw):
    if raw in (None, ""):
        return []
    if isinstance(raw, list):
        return list(raw)
    try:
        decoded = json.loads(raw)
    except Exception:
        return []
    return decoded if isinstance(decoded, list) else []


def sip_clean_headers(value):
    headers = []
    items = value if isinstance(value, list) else sip_parse_json_list(value)
    for item in items:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            header_value = str(item.get("value") or "").strip()
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            name = str(item[0] or "").strip()
            header_value = str(item[1] or "").strip()
        else:
            continue
        if not name or ":" in name or "\r" in name or "\n" in name:
            continue
        if "\r" in header_value or "\n" in header_value:
            continue
        headers.append({"name": name, "value": header_value})
    return headers


def sip_clean_output_mode(value):
    mode = str(value or SIP_OUTPUT_MODE_PAGE).strip().lower()
    return mode if mode in {SIP_OUTPUT_MODE_PAGE, SIP_OUTPUT_MODE_TELEPHONE} else SIP_OUTPUT_MODE_PAGE


def sip_clean_retry_limit(value):
    try:
        limit = int(str(value or "0").strip())
    except (TypeError, ValueError):
        limit = 0
    return max(0, min(8, limit))


def sip_clean_retry_delay(value):
    try:
        delay = int(str(value or "5").strip())
    except (TypeError, ValueError):
        delay = 5
    return max(5, min(60, delay))


def sip_clean_answer_timeout(value):
    try:
        timeout = int(str(value or "45").strip())
    except (TypeError, ValueError):
        timeout = 45
    return max(0, min(3600, timeout))


def sip_clean_playback_delay(value, default):
    try:
        delay = int(value)
    except (TypeError, ValueError):
        delay = default
    return max(0, min(3600, delay))


def sip_clean_alert_info_mode(value):
    mode = str(value or "").strip()
    return mode if mode in set(SIP_ALERT_INFO_PRESETS) | {"custom", ""} else ""


def sip_clean_outbound_nat(value):
    mode = str(value or "auto").strip().lower()
    return mode if mode in SIP_OUTPUT_NAT_MODES else "auto"


def sip_clean_transport(value):
    token = str(value or "udp").strip().lower()
    return token if token in {"dns", "udp", "tcp", "tls"} else "udp"


def sip_trunk_servers(row):
    servers = []
    data = sip_parse_json_list(row.get("servers_json"))
    if not data:
        ipaddr = str(row.get("ipaddr") or "").strip()
        if ipaddr:
            servers.append({"server": ipaddr, "outbound_proxy": "", "transport": "udp", "port": 5060, "expires": 300})
        return servers
    for item in data[:8]:
        if not isinstance(item, dict):
            continue
        server = str(item.get("server") or "").strip()
        proxy = str(item.get("outbound_proxy") or "").strip()
        transport = sip_clean_transport(item.get("transport") or "udp")
        try:
            port = int(str(item.get("port") or "").strip() or ("5061" if transport == "tls" else "5060"))
        except (TypeError, ValueError):
            port = 5061 if transport == "tls" else 5060
        if port < 1 or port > 65535:
            port = 5061 if transport == "tls" else 5060
        try:
            expires = int(str(item.get("expires") or "").strip() or "300")
        except (TypeError, ValueError):
            expires = 300
        expires = max(60, min(86400, expires))
        servers.append(
            {
                "server": server,
                "outbound_proxy": proxy,
                "transport": transport,
                "port": port,
                "expires": expires,
            }
        )
    return servers


def sip_fetch_trunk_rows(include_ip=False):
    ensure_siptrunks_schema()
    sql = (
        f"SELECT `id`, `name`, `auth`, `trunk_type`, `username`, `password`, `ipaddr`, `status`, "
        f"`holdbehavior`, `callerid_number`, `callerid_name`, `servers_json`, `outbound_nat`, "
        f"`connected_server`, `connected_transport` FROM `{SIP_TRUNK_TABLE}` WHERE speaker_delay IS NULL ORDER BY `id` ASC"
    )
    rows = sip_query_all(sql)
    if include_ip:
        return rows
    return [
        row
        for row in rows
        if siptrunks_is_outbound_row(row) or str(row.get("auth") or "").upper() == "IP"
    ]


def sip_fetch_output_rows():
    ensure_siptrunks_schema()
    return sip_query_all(
        f"SELECT o.*, t.name AS trunk_name, t.status AS trunk_status, t.auth AS trunk_auth, "
        f"t.trunk_type AS trunk_trunk_type, t.connected_server AS trunk_connected_server, "
        f"t.username AS trunk_username, t.password AS trunk_password, t.ipaddr AS trunk_ipaddr, "
        f"t.servers_json AS trunk_servers_json, t.outbound_nat AS trunk_outbound_nat, "
        f"t.connected_transport AS trunk_connected_transport "
        f"FROM `{SIP_OUTPUT_TABLE}` o "
        f"LEFT JOIN `{SIP_TRUNK_TABLE}` t ON t.id = o.trunk_id "
        f"WHERE o.trunk_id<>%s ORDER BY o.name ASC, o.id ASC",
        (freepbx.DESTINATION_TRUNK_ID,),
    )


def sip_fetch_output_row(row_id):
    rows = sip_query_all(
        f"SELECT o.*, t.name AS trunk_name, t.status AS trunk_status, t.auth AS trunk_auth, "
        f"t.trunk_type AS trunk_trunk_type, t.connected_server AS trunk_connected_server, "
        f"t.username AS trunk_username, t.password AS trunk_password, t.ipaddr AS trunk_ipaddr, "
        f"t.servers_json AS trunk_servers_json, t.outbound_nat AS trunk_outbound_nat, "
        f"t.connected_transport AS trunk_connected_transport "
        f"FROM `{SIP_OUTPUT_TABLE}` o "
        f"LEFT JOIN `{SIP_TRUNK_TABLE}` t ON t.id = o.trunk_id "
        f"WHERE o.id=%s AND o.trunk_id<>%s LIMIT 1",
        (row_id, freepbx.DESTINATION_TRUNK_ID),
    )
    return rows[0] if rows else None


def sip_output_endpoint_count():
    rows = sip_query_all(f"SELECT COUNT(*) AS total FROM `{SIP_OUTPUT_TABLE}` WHERE trunk_id<>%s",
                         (freepbx.DESTINATION_TRUNK_ID,))
    if not rows:
        return 0
    return int(rows[0].get("total") or 0)


def sip_message_override_capabilities(freepbx_destination=False):
    trunk_match = "=" if freepbx_destination else "<>"
    rows = sip_query_all(
        f"SELECT "
        f"MAX(CASE WHEN allow_cid_override=1 THEN 1 ELSE 0 END) AS cid_enabled, "
        f"MAX(CASE WHEN allow_cnam_override=1 THEN 1 ELSE 0 END) AS cnam_enabled "
        f"FROM `{SIP_OUTPUT_TABLE}` WHERE trunk_id{trunk_match}%s",
        (freepbx.DESTINATION_TRUNK_ID,),
    )
    if not rows:
        return {"cid": False, "cnam": False}
    row = rows[0]
    return {
        "cid": bool(int(row.get("cid_enabled") or 0)),
        "cnam": bool(int(row.get("cnam_enabled") or 0)),
    }


def get_siptrunks_endpoint_status():
    ensure_siptrunks_schema()
    endpoints = []
    conn = get_dict_db_connection()
    try:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    f"SELECT `id`, `name`, `auth`, `trunk_type`, `username`, `ipaddr`, `status`, `connected_server` "
                    f"FROM `{SIP_TRUNK_TABLE}` WHERE speaker_delay IS NULL ORDER BY `id` ASC"
                )
                rows = cur.fetchall()
            except pymysql.MySQLError as exc:
                log(f"siptrunks endpoint status error: {exc}")
                rows = []
            try:
                cur.execute(
                    f"SELECT o.`id`, o.`name`, o.`number`, o.`mode`, o.`trunk_id`, "
                    f"t.`name` AS trunk_name, t.`status` AS trunk_status, t.`connected_server` "
                    f"FROM `{SIP_OUTPUT_TABLE}` o "
                    f"LEFT JOIN `{SIP_TRUNK_TABLE}` t ON t.id = o.trunk_id "
                    f"WHERE o.trunk_id<>%s ORDER BY o.`name` ASC, o.`id` ASC",
                    (freepbx.DESTINATION_TRUNK_ID,),
                )
                output_rows = cur.fetchall()
            except pymysql.MySQLError as exc:
                log(f"siptrunks output status error: {exc}")
                output_rows = []
    finally:
        conn.close()
    for row in rows:
        trunk_status = siptrunks_status_label(row)
        endpoints.append(
            {
                "id": f"trunk-{row.get('id')}",
                "name": siptrunks_row_name(row),
                "address": "",
                "model": "",
                "status": trunk_status,
                "type": siptrunks_row_type(row),
                "direction": "Input",
                "output_capable": False,
                "bell_capable": False,
                "capabilities": ["management", "sip"],
            }
        )
    for row in output_rows:
        simple = row.get("mode") == SIP_OUTPUT_MODE_SIMPLE
        trunk_name = str(row.get("trunk_name") or f"Trunk {row.get('trunk_id')}")
        trunk_status = str(row.get("trunk_status") or "").strip()
        connected_server = str(row.get("connected_server") or "").strip()
        meta = trunk_name
        if connected_server and not simple:
            meta = f"{meta} - {connected_server}"
        endpoints.append(
            {
                "id": f"{'simple' if simple else 'number'}-{row.get('id')}",
                "name": (row["name"] or row["number"]) if simple else sip_output_row_name(row),
                "address": str(row.get("number") or ""),
                "model": meta,
                "status": trunk_status if str(row.get("mode") or "").strip().lower() == SIP_OUTPUT_MODE_TELEPHONE else "",
                "type": SIP_SIMPLE_LABEL if simple else sip_output_row_type(row),
                "direction": "Output",
                "output_capable": True,
                "bell_capable": not simple,
                "available": True,
                "capabilities": ["management", "sip", "output"] + ([] if simple else ["bells"]),
            }
        )
    return {
        "module": "siptrunks",
        "display_name": "SIP Trunks",
        "name": "SIP Trunks",
        "description": "Interconnect Open Paging Server with a VoIP-based PBX or ITSP",
        "system_builtin": True,
        "enabled": True,
        "loaded": True,
        "trusted": True,
        "can_load": True,
        "input_capable": True,
        "output_capable": bool(output_rows),
        "endpoints": endpoints,
    }


def h(value):
    return html.escape("" if value is None else str(value), quote=True)


def sip_query_all(sql, params=None):
    conn = get_dict_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params or ())
            return cur.fetchall()
    finally:
        conn.close()


def sip_execute(sql, params=None):
    conn = get_dict_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params or ())
        conn.commit()
    finally:
        conn.close()


def sip_valid_ip(value):
    import ipaddress

    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def sip_valid_ip_or_network(value):
    import ipaddress

    try:
        if "/" in str(value):
            ipaddress.ip_network(value, strict=False)
        else:
            ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def sip_clean_groups(raw):
    parts = raw if isinstance(raw, list) else re.split(r"[.,\s]+", str(raw or ""))
    clean = []
    for part in (str(part).strip() for part in parts):
        if part and part not in clean:
            clean.append(part)
    return ".".join(clean)


def sip_fetch_groups():
    try:
        rows = sip_query_all("SELECT `id`, `name` FROM `groups` ORDER BY CAST(`id` AS UNSIGNED), `id`")
    except Exception:
        rows = []
    if all_recipients_disabled():
        return list(rows)
    return [{"id": "0", "name": "All Recipients"}] + list(rows)


def sip_fetch_messages():
    try:
        conn = get_dict_db_connection()
        try:
            with conn.cursor() as cur:
                columns = sip_table_columns(cur, "messages")
                id_column = "messageid" if "messageid" in columns else "id" if "id" in columns else None
                if not id_column:
                    return []
                name_column = "name" if "name" in columns else id_column
                cur.execute(
                    f"SELECT `{id_column}` AS id, `{name_column}` AS name "
                    f"FROM `messages` ORDER BY CAST(`{id_column}` AS UNSIGNED), `{id_column}`"
                )
                return cur.fetchall()
        finally:
            conn.close()
    except Exception:
        return []


def sip_play_stream_trigger(source_kind, source_value):
    source_kind = str(source_kind or "").strip().lower()
    source_value = str(source_value or "").strip()
    if source_kind == "network":
        sources = multicast_rtp_clean_source_list([source_value])
        if not sources:
            raise ValueError("Enter a network stream URL.")
        source = sources[0]
    elif source_kind == "linein":
        sources = multicast_rtp_clean_source_list([{"kind": "linein", "input_id": source_value}])
        source = sources[0]["input_id"]
    else:
        raise ValueError("Choose a network stream or Line-in source.")
    trigger = f"playstream:{source_kind}:{source}"
    if len(trigger) > 2048:
        raise ValueError("The network stream URL is too long.")
    return trigger


def sip_play_asset_path(name):
    from sip.video import FILE_FORMATS

    if not name or name.startswith(".") or any(char in name for char in "\0/\\:"):
        return None
    root = Path(os.getenv("ASSET_PATH", "/var/lib/openpagingserver/assets")).resolve()
    path = root / name
    if path.suffix.lower() in {".wav", ".mp3", ".ogg"} | FILE_FORMATS.keys() and not path.is_symlink() and path.is_file():
        return path
    return None


def sip_dialplan_trigger(trigger_type, message_id, wakeup_trunk_id="", disa_frequency="",
                         play_stream_kind="", play_stream_source="", *, disa_outbound=False, paging_mode="live",
                         asset_name="", user=None):
    if trigger_type == "page" and paging_mode == "valet":
        return "page:valet"
    if trigger_type in {"intercom","manualbell"}:
        return trigger_type + ":" + message_id
    if trigger_type == "message":
        return "message:" + str(message_id or "").strip()
    if trigger_type == "wakeup":
        return "wakeup:" + (wakeup_trunk_id or wakeup.ORIGIN_TRUNK)
    if trigger_type == "playstream":
        return sip_play_stream_trigger(play_stream_kind, play_stream_source)
    if trigger_type == "playasset":
        from srv.web.app import user_can_access_asset

        if not sip_play_asset_path(asset_name) or not user_can_access_asset(user, asset_name):
            raise ValueError("Choose an available audio asset.")
        return "playasset:" + asset_name
    if trigger_type == "disa":
        trigger = "disa"
        if disa_frequency in {"2600", "2400"}:
            trigger += ":" + disa_frequency
        if disa_outbound:
            trigger += ":outbound"
        return trigger
    if trigger_type in {"page", "panic", "#testtone", "#echotest"}:
        return trigger_type
    return "page"


def sip_split_dialplan_trigger(value):
    if str(value).startswith("manualbell:"):
        return "manualbell", value.split(":",1)[1]
    if str(value).startswith("intercom:"):
        return "intercom", value.split(":", 1)[1]
    value = str(value or "page").strip()
    if value.startswith("message:"):
        return "message", value.split(":", 1)[1]
    if value.startswith(("playstream:", "playasset:")):
        trigger_type, _, arg = value.partition(":")
        return trigger_type, arg
    if value == "wakeup" or value.startswith("wakeup:"):
        return "wakeup", value.partition(":")[2] or wakeup.ORIGIN_TRUNK
    if value == "disa" or value.startswith("disa:"):
        frequency, _ = sip_routes.disa_options(value.partition(":")[2])
        return "disa", frequency
    if value in {"page", "panic", "#testtone", "#echotest"}:
        return value, ""
    return "page", ""


def sip_form_frame(body):
    return (
        "<style>.input-group-picker summary{display:flex;align-items:center;justify-content:space-between;gap:8px;cursor:pointer}"
        ".input-group-picker summary::after{content:\"\";width:.45em;height:.45em;border:solid currentColor;border-width:0 2px 2px 0;transform:rotate(45deg)}"
        ".input-group-picker[open] summary::after{transform:rotate(225deg)}"
        "body{font-family:var(--ops-ui-font, Tahoma,sans-serif);margin:0;padding:20px;color:#202124;background:#fff}"
        ".control:focus-visible,button:focus-visible,.md-checkbox-container input:focus-visible + .md-checkmark{outline:2px solid var(--ops-accent);outline-offset:2px}"
        ".sip-partitions .dropdown-panel{position:static;margin-top:6px}.sip-partitions summary{overflow-wrap:anywhere;display:flex;justify-content:space-between;align-items:center;gap:12px}.row,#answerOptions{min-width:0}"
        ".sip-partitions summary:after{content:'';width:7px;height:7px;flex:none;border:solid currentColor;border-width:0 2px 2px 0;transform:rotate(45deg);margin-right:4px}"
        ".sip-partitions[open] summary{border-color:var(--ops-accent)}.sip-partitions[open] summary:after{transform:rotate(225deg)}"
        ".sip-choices{display:grid;gap:12px;max-height:16rem;overflow:auto;padding:10px 6px;overflow-wrap:anywhere}"
        ".sip-details{display:grid;grid-template-columns:auto minmax(0,1fr);gap:12px 20px;margin:0;padding:16px;border-radius:16px;background:color-mix(in srgb,var(--ops-accent) 10%,transparent)}"
        ".sip-details dd{margin:0;overflow-wrap:anywhere;white-space:pre-wrap}.sip-details dt{font-weight:500}"
        ".form-surface,.surface{max-width:720px;background:#fff;border:1px solid #e6e8eb;border-radius:8px;padding:18px;box-shadow:0 1px 3px rgba(0,0,0,.08)}"
        ".grid{display:grid;gap:14px}.row{display:grid;gap:6px}label{font-weight:500}.control,input,select{padding:10px 11px;border:1px solid #ccd1d5;border-radius:6px;font:inherit;box-sizing:border-box;width:100%;background:#fff;color:#202124}.short-control,.short{max-width:180px}"
        "button,.button{background:var(--ops-accent);color:var(--ops-on-accent,#fff);border:0;border-radius:999px;padding:10px 14px;font:inherit;cursor:pointer;justify-self:start;text-decoration:none}.danger{background:#C62828}"
        ".success{background:#E8F5E9;border:1px solid #A5D6A7;color:#1B5E20;padding:10px;border-radius:6px;margin-bottom:12px}.error{background:#FFEBEE;border:1px solid #EF9A9A;color:#B71C1C;padding:10px;border-radius:6px;margin-bottom:12px}.notice{background:#FFF8E1;border:1px solid #FFE082;color:#5D4037;padding:10px;border-radius:6px;margin-bottom:12px;line-height:1.4}.meta{color:#5f6368;margin:0 0 14px}.advanced{border:1px solid #e6e8eb;border-radius:6px;overflow:hidden}.advanced summary{cursor:pointer;padding:10px 11px;font-weight:500}.advanced-body{border-top:1px solid #e6e8eb;padding:12px;display:grid;gap:14px}"
        ".dropdown-checklist{position:relative}.dropdown-checklist summary{list-style:none;cursor:pointer;padding:10px 11px;border:1px solid #ccd1d5;border-radius:6px;background:#fff}.dropdown-checklist summary::-webkit-details-marker{display:none}.dropdown-panel{position:absolute;top:calc(100% + 6px);left:0;right:0;z-index:20;border:1px solid #d8dde2;border-radius:6px;padding:8px;display:grid;gap:6px;max-height:220px;overflow:auto;background:#fff;box-shadow:0 8px 18px rgba(0,0,0,.14)}"
        ".md-checkbox-container{display:flex;align-items:center;position:relative;cursor:pointer;font-size:14px;font-weight:400;color:#202124;user-select:none;width:100%;gap:12px}.md-checkbox-container input{position:absolute;opacity:0;cursor:pointer;height:0;width:0}.md-checkmark{position:relative;display:inline-block;flex:0 0 auto;height:20px;width:20px;background:#fff;border:2px solid #5f6368;border-radius:2px;transition:all .2s}.md-checkbox-container:hover input ~ .md-checkmark{border-color:#202124}.md-checkbox-container input:checked ~ .md-checkmark{background:var(--ops-accent);border-color:var(--ops-accent)}.md-checkmark:after{content:\"\";position:absolute;display:none;left:6px;top:2px;width:4px;height:10px;border:solid #fff;border-width:0 2px 2px 0;transform:rotate(45deg)}.md-checkbox-container input:checked ~ .md-checkmark:after{display:block}.md-checkbox-text{flex:1 1 auto;min-width:0}.check.disabled{opacity:.55}.switch-row{display:flex;align-items:center;gap:10px}.switch{position:relative;width:44px;height:24px}.switch input{opacity:0;width:0;height:0}.slider{position:absolute;cursor:pointer;inset:0;background:#9aa0a6;border-radius:999px;transition:.2s}.slider:before{content:\"\";position:absolute;height:18px;width:18px;left:3px;top:3px;background:#fff;border-radius:50%;transition:.2s;box-shadow:0 1px 2px rgba(0,0,0,.25)}.switch input:checked + .slider{background:var(--ops-accent)}.switch input:checked + .slider:before{transform:translateX(20px)}.hint{color:#5f6368;font-size:.9em}"
        "@media(prefers-color-scheme:dark){body{background:#1e1e1e;color:#e0e0e0}.form-surface,.surface{background:#232323;border-color:#333;box-shadow:none}.control,input,select,.dropdown-checklist summary,.dropdown-panel{background:#171717;border-color:#3a3a3a;color:#eee}.notice{background:#332800;border-color:#5f4b00;color:#FFE8A3}.advanced{border-color:#333}.advanced-body{border-top-color:#333}button,.button{background:var(--ops-accent);color:var(--ops-on-accent,#fff)}.danger{background:#EF9A9A}.meta,.hint,.md-checkbox-container{color:#aaa}.md-checkmark{border-color:#9AA0A6;background:#171717}.md-checkbox-container:hover input ~ .md-checkmark{border-color:#E8EAED}.md-checkbox-container input:checked ~ .md-checkmark{background:var(--ops-accent);border-color:var(--ops-accent)}.md-checkmark:after{border-color:#171717}.switch input:checked + .slider{background:var(--ops-accent)}}</style>"
        + body
    )


def sip_dialplan_fields(values, user):
    from srv.web.app import visible_asset_paths_for_user

    selected_groups = set(str(values["group"] or "").split(".")) if values.get("group") else set()
    group_options = "".join(
        f"""<label class="check md-checkbox-container"><input type="checkbox" class="group-check" value="{h(row.get("id"))}" data-label="{h("All Recipients" if str(row.get("id")) == "0" else row.get("name") or row.get("id"))}"{" checked" if str(row.get("id")) in selected_groups else ""}><span class="md-checkmark"></span><span class="md-checkbox-text">{h("All Recipients" if str(row.get("id")) == "0" else str(row.get("id")) + (" - " + str(row.get("name")) if row.get("name") else ""))}</span></label>"""
        for row in sip_fetch_groups()
    )
    if not group_options:
        group_options = '<span class="hint">No groups configured.</span>'
    message_options = "".join(
        f'<option value="{h(row.get("id"))}"{" selected" if str(row.get("id")) == values["message_id"] else ""}>{h(row.get("id"))} - {h(row.get("name") or "")}</option>'
        for row in sip_fetch_messages()
    )
    asset_options = "".join(
        f'<option value="{h(path.name)}"{" selected" if path.name == values.get("asset_name") else ""}>{h(path.name)}</option>'
        for path in visible_asset_paths_for_user(user)
        if sip_play_asset_path(path.name)
    )
    wakeup_available = wakeup.enabled(get_db_connection)
    trigger_choices = [("page", "Paging"), ("intercom", "Group Intercom"), ("manualbell", "Manual Bell"), ("message", "Send Message"), ("panic", "Panic Button"),
                       ("playasset", "Play Asset"), ("playstream", "Play Stream"), ("#testtone", "Milliwatt Test Tone"),
                       ("#echotest", "Echo Test"), ("disa", "DISA")]
    if wakeup_available or values["trigger_type"] == "wakeup":
        trigger_choices.append(("wakeup", "Wake Up Calls" if wakeup_available else "Wake Up Calls (disabled)"))
    trigger_options = "".join(
        f'<option value="{h(value)}"{" selected" if value == values["trigger_type"] else ""}>{h(label)}</option>'
        for value, label in trigger_choices
    )
    trunk_options = "".join(
        f'<option value="{h(key)}"{" selected" if key == values.get("wakeup_trunk_id") else ""}>{h(label)}</option>'
        for key,label in wakeup_routes().items()
    ) if wakeup_available or values["trigger_type"] == "wakeup" else ""
    if values.get("wakeup_trunk_id") == wakeup.ORIGIN_TRUNK:
        trunk_options += f'<option value="{wakeup.ORIGIN_TRUNK}" selected>Origin trunk</option>'
    linein_options = "".join(
        f'<option value="{h(source["id"])}"{" selected" if source["id"] == values.get("play_stream_source") else ""}>{h(source["name"])}</option>'
        for source in sound_card_input_sources()
    )
    stream_kind = values.get("play_stream_kind") or "network"
    network_stream_selected = " selected" if stream_kind == "network" else ""
    linein_selected = " selected" if stream_kind == "linein" else ""
    return f"""<div class="row"><label>Name</label><input class="control" name="name" value="{h(values["name"])}" required></div>
<div class="row"><label>Extension</label><input class="control short-control" name="extension" id="extension" value="{h(values["extension"])}" required pattern="[0-9*#]*" inputmode="tel"></div>
<div class="row"><label>Trigger</label><select class="control" name="trigger_type" id="triggerType">{trigger_options}</select></div>
<div class="row trigger-extra" id="pagingModeRow">
  <label for="pagingMode">Paging Mode</label>
  <select class="control" name="paging_mode" id="pagingMode">
    <option value="live">Live</option>
    <option value="valet"{" selected" if values.get("paging_mode") == "valet" else ""}>Valet (Ad-Hoc)</option>
  </select>
</div>
{routing_fields(values)}
{values.get("bell_fields","")}
<label class="switch-row" id="disaOutboundRow" style="display:none">
  <input type="checkbox" name="disa_outbound" value="1" id="disaOutbound" style="width:auto"{" checked" if values.get("disa_outbound") else ""}>
  <span>Allow outbound routes in the caller's accessible partitions</span>
</label>
<label class="switch-row" id="disaSupervisionRow" style="display:none">
  <input type="checkbox" name="disa_supervision" value="1" id="disaSupervision" style="width:auto"{" checked" if values.get("disa_supervision") else ""}>
  <span>Enable inband answer supervision</span>
</label>
<div class="row" id="disaFrequencyRow" style="display:none">
  <label for="disaFrequency">Frequency</label>
  <select class="control short-control" name="disa_frequency" id="disaFrequency">
    <option value="2600">2600 Hz</option>
    <option value="2400"{" selected" if values.get("disa_frequency") == "2400" else ""}>2400 Hz</option>
  </select>
</div>
<div class="row trigger-extra" id="messageRow"><label>Message</label><select class="control" name="message_id"><option value="">Choose a message</option>{message_options}</select></div>
<div class="row trigger-extra" id="wakeupTrunkRow"><label for="wakeupTrunk">Callback route</label><select class="control" name="wakeup_trunk_id" id="wakeupTrunk">{trunk_options}</select></div>
<div class="row trigger-extra" id="playAssetRow">
  <label for="playAsset">Asset</label>
  <select class="control" name="asset_name" id="playAsset"><option value="">Choose an asset</option>{asset_options}</select>
</div>
<div class="row trigger-extra" id="playStreamRow">
  <label for="playStreamKind">Stream source</label>
  <select class="control" name="play_stream_kind" id="playStreamKind">
    <option value="network"{network_stream_selected}>Network Stream</option>
    <option value="linein"{linein_selected}>Line-in</option>
  </select>
  <input class="control" type="text" name="play_stream_source" id="playStreamNetwork" value="{h(values.get("play_stream_source") if stream_kind == "network" else "")}" placeholder="https://... or rtp://host:port">
  <select class="control" name="play_stream_linein" id="playStreamLinein">
    <option value="">Choose a Line-in source</option>{linein_options}
  </select>
</div>
<div class="row trigger-extra" id="groupRow"><label>Groups</label><input type="hidden" name="group" id="groupValue" value="{h(values["group"])}"><details class="dropdown-checklist" id="groupDropdown"><summary id="groupSummary">Select groups</summary><div class="dropdown-panel">{group_options}</div></details></div>
<label class="switch-row" id="passcodeToggleRow"><span>Use a passcode</span><span class="switch"><input type="checkbox" name="require_passcode" value="1" id="requirePasscode"{" checked" if values.get("require_passcode") == "1" else ""}><span class="slider"></span></span></label>
<div class="row" id="passcodeRow"><label>Passcode</label><input class="control short-control" name="passcode" id="passcode" value="{h(values["passcode"])}" pattern="[0-9A-D]*" inputmode="text"></div>
<script>
const triggerType = document.getElementById('triggerType');
const groupRow = document.getElementById('groupRow');
const messageRow = document.getElementById('messageRow');
const wakeupTrunk = document.getElementById('wakeupTrunk');
const playAsset = document.getElementById('playAsset');
const playStreamRow = document.getElementById('playStreamRow');
const playStreamKind = document.getElementById('playStreamKind');
const playStreamNetwork = document.getElementById('playStreamNetwork');
const playStreamLinein = document.getElementById('playStreamLinein');
const disaSupervision = document.getElementById('disaSupervision');
const disaFrequency = document.getElementById('disaFrequency');
const requirePasscode = document.getElementById('requirePasscode');
const passcodeToggleRow = document.getElementById('passcodeToggleRow');
const passcodeRow = document.getElementById('passcodeRow');
const passcode = document.getElementById('passcode');
const extension = document.getElementById('extension');
const groupValue = document.getElementById('groupValue');
const groupChecks = Array.from(document.querySelectorAll('.group-check'));
const groupSummary = document.getElementById('groupSummary');
function syncTrigger() {{
  const value = triggerType.value;
  document.getElementById('pagingModeRow').style.display = value === 'page' ? 'grid' : 'none';
  document.getElementById('intercomOptions').hidden = value !== 'intercom';
  document.getElementById('bellOptions').hidden = value !== 'manualbell';
  document.querySelector('[name=bell_schedule]').required = value === 'manualbell';
  const usesGroups = value === 'page' || value === 'message' || value === 'panic';
  const isPanicButton = value === 'panic';
  const isWakeup = value === 'wakeup';
  groupRow.style.display = usesGroups ? 'grid' : 'none';
  messageRow.style.display = value === 'message' ? 'grid' : 'none';
  document.getElementById('wakeupTrunkRow').style.display = isWakeup ? 'grid' : 'none';
  wakeupTrunk.required = isWakeup;
  const isPlayAsset = value === 'playasset';
  document.getElementById('playAssetRow').style.display = isPlayAsset ? 'grid' : 'none';
  playAsset.required = isPlayAsset;
  playAsset.disabled = !isPlayAsset;
  playStreamRow.style.display = value === 'playstream' ? 'grid' : 'none';
  syncPlayStreamSource();
  passcodeToggleRow.style.display = isPanicButton ? 'none' : 'flex';
  if (isPanicButton) requirePasscode.checked = false;
  syncDisaSupervision();
  syncPasscode();
}}
function syncPlayStreamSource() {{
  const isNetwork = playStreamKind.value === 'network';
  playStreamNetwork.style.display = isNetwork ? 'block' : 'none';
  playStreamNetwork.required = triggerType.value === 'playstream' && isNetwork;
  playStreamNetwork.disabled = !isNetwork;
  playStreamLinein.style.display = isNetwork ? 'none' : 'block';
  playStreamLinein.required = triggerType.value === 'playstream' && !isNetwork;
  playStreamLinein.disabled = isNetwork;
}}
function syncDisaSupervision() {{
  const isDisa = triggerType.value === 'disa';
  const enabled = isDisa && disaSupervision.checked;
  document.getElementById('disaOutboundRow').style.display = isDisa ? 'flex' : 'none';
  document.getElementById('disaOutbound').disabled = !isDisa;
  document.getElementById('disaSupervisionRow').style.display = isDisa ? 'flex' : 'none';
  document.getElementById('disaFrequencyRow').style.display = enabled ? 'grid' : 'none';
  disaSupervision.disabled = !isDisa;
  disaFrequency.disabled = !enabled;
}}
function syncPasscode() {{
  passcodeRow.style.display = requirePasscode.checked ? 'grid' : 'none';
  if (!requirePasscode.checked) passcode.value = '';
}}
function syncGroupsFromChecks() {{
  const selectedInputs = groupChecks.filter(input => input.checked);
  const selected = selectedInputs.map(input => input.value);
  groupValue.value = selected.join('.');
  groupSummary.textContent = selectedInputs.length ? selectedInputs.map(input => input.dataset.label || input.value).join(', ') : 'Select groups';
}}
function syncAllRecipients() {{
  const all = groupChecks.find(input => input.value === '0');
  if (!all) {{
    syncGroupsFromChecks();
    return;
  }}
  if (all.checked) {{
    groupChecks.forEach(input => {{
      if (input !== all) {{
        input.checked = false;
        input.disabled = true;
        input.closest('.check')?.classList.add('disabled');
      }}
    }});
  }} else {{
    groupChecks.forEach(input => {{
      input.disabled = false;
      input.closest('.check')?.classList.remove('disabled');
    }});
  }}
  syncGroupsFromChecks();
}}
function blockInvalidInput(input, pattern) {{
  input.addEventListener('beforeinput', event => {{
    if (event.data && !pattern.test(event.data)) event.preventDefault();
  }});
}}
triggerType.addEventListener('change', syncTrigger);
playStreamKind.addEventListener('change', syncPlayStreamSource);
disaSupervision.addEventListener('change', syncDisaSupervision);
requirePasscode.addEventListener('change', syncPasscode);
passcode.addEventListener('input', () => {{ passcode.value = passcode.value.toUpperCase().replace(/[^0-9A-D]/g, ''); }});
extension.addEventListener('input', () => {{ extension.value = extension.value.replace(/[^0-9*#]/g, ''); }});
blockInvalidInput(extension, /^[0-9*#]+$/);
blockInvalidInput(passcode, /^[0-9A-Da-d]+$/);
groupChecks.forEach(input => input.addEventListener('change', syncAllRecipients));
document.getElementById('dialplanForm').addEventListener('submit', syncGroupsFromChecks);
syncTrigger();
syncPasscode();
syncAllRecipients();
</script>"""


def sip_trunk_output_choices():
    choices = []
    for row in sip_fetch_trunk_rows(include_ip=True):
        auth_type = str(row.get("auth") or "").upper()
        trunk_type = str(row.get("trunk_type") or "").upper()
        if auth_type == "IP" or siptrunks_is_outbound_row(row):
            choices.append(row)
        elif trunk_type == SIP_TRUNK_TYPE_INBOUND_AUTH or auth_type == "USERPASS":
            choices.append(row)
    return choices


def sip_number_form_values(row=None):
    row = row or {}
    headers = sip_clean_headers(row.get("headers_json"))
    if not headers:
        headers = [{"name": "", "value": ""}]
    return {
        "name": str(row.get("name") or ""),
        "trunk_id": str(row.get("trunk_id") or ""),
        "number": str(row.get("number") or ""),
        "cid_number": str(row.get("cid_number") or ""),
        "cnam_name": str(row.get("cnam_name") or ""),
        "allow_cid_override": "1" if str(row.get("allow_cid_override") or "0") in {"1", "true", "True"} else "",
        "allow_cnam_override": "1" if str(row.get("allow_cnam_override") or "0") in {"1", "true", "True"} else "",
        "mode": sip_clean_output_mode(row.get("mode") or SIP_OUTPUT_MODE_PAGE),
        "amd_enabled": "1" if str(row.get("amd_enabled") or "0") in {"1", "true", "True"} else "",
        "amd_action": str(row.get("amd_action") or "hangup"),
        "amd_retry_limit": str(sip_clean_retry_limit(row.get("amd_retry_limit") or 0)),
        "message_audience": str(row.get("message_audience") or "internal"),
        "announcement_prompt": str(row.get("announcement_prompt") or ""),
        "announcement_prompt_high": str(row.get("announcement_prompt_high") or ""),
        "announcement_prompt_emergency": str(row.get("announcement_prompt_emergency") or ""),
        "replay_prompt": str(row.get("replay_prompt") or ""),
        "announcement_delay": str(sip_clean_playback_delay(row.get("announcement_delay"), 3)),
        "answer_delay": str(sip_clean_playback_delay(row.get("answer_delay"), 1)),
        "amd_retry_delay": str(sip_clean_retry_delay(row.get("amd_retry_delay") or 5)),
        "answer_timeout": str(sip_clean_answer_timeout(row.get("answer_timeout") or 45)),
        "answer_timeout_retry_limit": str(sip_clean_retry_limit(row.get("answer_timeout_retry_limit") or 0)),
        "answer_timeout_retry_delay": str(sip_clean_retry_delay(row.get("answer_timeout_retry_delay") or 5)),
        "alert_info_mode": sip_clean_alert_info_mode(row.get("alert_info_mode") or ""),
        "alert_info_value": str(row.get("alert_info_value") or ""),
        "headers": headers,
    }


def sip_outbound_trunk_form_values(row=None):
    row = row or {}
    servers = row.get("servers") if isinstance(row.get("servers"), list) else sip_trunk_servers(row)
    clean_servers = []
    for item in servers[:8]:
        if not isinstance(item, dict):
            continue
        clean_servers.append(
            {
                "server": str(item.get("server") or ""),
                "outbound_proxy": str(item.get("outbound_proxy") or ""),
                "transport": sip_clean_transport(item.get("transport") or "udp"),
                "port": str(item.get("port") or (5061 if sip_clean_transport(item.get("transport") or "udp") == "tls" else 5060)),
                "expires": str(max(60, min(86400, int(item.get("expires") or 300)))),
                "transport_auto": "0" if str(item.get("server") or "").strip() else "1",
            }
        )
    while len(clean_servers) < 8:
        clean_servers.append(
            {
                "server": "",
                "outbound_proxy": "",
                "transport": "udp",
                "port": "",
                "expires": "300",
                "transport_auto": "1",
            }
        )
    return {
        "name": str(row.get("name") or ""),
        "username": str(row.get("username") or ""),
        "password": str(row.get("password") or ""),
        "callerid_number": str(row.get("callerid_number") or ""),
        "callerid_name": str(row.get("callerid_name") or ""),
        "outbound_nat": sip_clean_outbound_nat(row.get("outbound_nat") or "auto"),
        "servers": clean_servers,
    }


def sip_outbound_server_values_from_form(form):
    servers = []
    for index in range(1, 9):
        prefix = f"server_{index}_"
        transport = sip_clean_transport(form.get(prefix + "transport", "udp"))
        servers.append(
            {
                "server": str(form.get(prefix + "host", "") or "").strip(),
                "outbound_proxy": str(form.get(prefix + "proxy", "") or "").strip(),
                "transport": transport,
                "port": str(form.get(prefix + "port", "") or "").strip(),
                "expires": str(form.get(prefix + "expires", "300") or "300").strip() or "300",
                "transport_auto": "1" if str(form.get(prefix + "transport_auto", "0") or "0").strip() == "1" else "0",
            }
        )
    return servers


def sip_collect_outbound_servers(form):
    if not str(form.get("server_1_host", "") or "").strip():
        raise ValueError("SIP Server 1 is required.")
    servers = []
    for index in range(1, 9):
        prefix = f"server_{index}_"
        server = form.get(prefix + "host", "").strip()
        proxy = form.get(prefix + "proxy", "").strip()
        transport = sip_clean_transport(form.get(prefix + "transport", "udp"))
        port_raw = form.get(prefix + "port", "").strip()
        expires_raw = form.get(prefix + "expires", "300").strip()
        default_port = "5061" if transport == "tls" else "5060"
        if not server and not proxy and str(expires_raw or "300") == "300" and (not port_raw or port_raw == default_port):
            continue
        if not server:
            raise ValueError(f"SIP Server {index} is required.")
        try:
            port = int(port_raw or default_port)
        except ValueError:
            raise ValueError(f"SIP Server {index} port is invalid.")
        if port < 1 or port > 65535:
            raise ValueError(f"SIP Server {index} port is invalid.")
        try:
            expires = int(expires_raw or "300")
        except ValueError:
            raise ValueError(f"SIP Server {index} registration expiry is invalid.")
        if expires < 60 or expires > 86400:
            raise ValueError(f"SIP Server {index} registration expiry must be between 60 and 86400 seconds.")
        servers.append(
            {
                "server": server,
                "outbound_proxy": proxy,
                "transport": transport,
                "port": port,
                "expires": expires,
            }
        )
    if not servers:
        raise ValueError("At least one SIP server is required.")
    return servers


def sip_collect_header_rows(form):
    names = form.getlist("header_name[]")
    values = form.getlist("header_value[]")
    headers = []
    for name, value in zip(names, values):
        name = str(name or "").strip()
        value = str(value or "").strip()
        if not name and not value:
            continue
        headers.append({"name": name, "value": value})
    return sip_clean_headers(headers)


def sip_collect_number_prompts(request, values, user):
    from srv.web.pages.messages.form_common import _audio_picker_options

    announcement_fields = [field for field, _, _ in SIP_ANNOUNCEMENT_TIERS]
    saved = {field: values.get(field, "") for field in (*announcement_fields, "replay_prompt")}
    values.update(dict.fromkeys(saved, ""))
    if values["mode"] != SIP_OUTPUT_MODE_TELEPHONE:
        return

    custom_announcement = "announcement_prompt" in request.form and request.form.get("announcement_prompt_source") == "asset"
    custom_replay = "replay_prompt" in request.form and request.form.get("replay_prompt_source") == "asset"
    allowed = (
        {item["name"] for item in _audio_picker_options() if item.get("supported")}
        if custom_announcement or custom_replay else set()
    )
    if "announcement_prompt" in request.form:
        values["announcement_prompt"] = "asset/" if custom_announcement else "default"
    if custom_announcement:
        for field in announcement_fields:
            chosen = request.form.get(f"{field}_asset", "")
            if chosen:
                value = f"asset/{chosen}"
                if chosen not in allowed and value != saved[field]:
                    raise ValueError("Choose an available audio asset for each announcement.")
                values[field] = value

    pending_upload = None
    if "replay_prompt" in request.form:
        values["replay_prompt"] = "asset/" if custom_replay else "default"
    if custom_replay:
        pending_upload = request.files.get("replay_prompt_upload")
        chosen = request.form.get("replay_prompt_asset", "")
        if not pending_upload:
            value = f"asset/{chosen}"
            if not chosen or (chosen not in allowed and value != saved["replay_prompt"]):
                raise ValueError("Choose an audio asset for the replay prompt.")
            values["replay_prompt"] = value
    if pending_upload:
        from srv.web.pages.assets.index import (
            clean_asset_name, safe_asset_path, validate_asset_file, asset_kind,
            user_asset_permissions, grant_temporary_asset_access,
        )

        if not user_asset_permissions(user)[2]:
            raise ValueError("You do not have permission to upload assets.")
        name = clean_asset_name(pending_upload.filename)
        target = safe_asset_path(name)
        try:
            with target.open("xb") as handle:
                try:
                    pending_upload.save(handle)
                except Exception:
                    handle.close()
                    target.unlink(missing_ok=True)
                    raise
        except FileExistsError:
            raise ValueError("An asset with that name already exists.") from None
        except OSError:
            raise ValueError("Upload failed.") from None
        error = validate_asset_file(target, name)
        if error or asset_kind(target, name) != "audio":
            target.unlink(missing_ok=True)
            raise ValueError(error or "Choose an audio file.")
        grant_temporary_asset_access(user, name)
        values["replay_prompt"] = f"asset/{name}"


def sip_prompt_asset_select_html(field, label, value, asset_names, *, placeholder="Choose an audio asset"):
    name = value.removeprefix("asset/")
    options = "".join(
        f'<option value="{h(item)}"{" selected" if item == name else ""}>{h(item)}</option>'
        for item in sorted(set(asset_names) | ({name} if name else set()), key=str.casefold)
    )
    return f"""<label class="row">{h(label)}
<select class="control" name="{field}_asset">
    <option value="">{h(placeholder)}</option>{options}
</select>
</label>"""


def sip_number_prompt_html(field, label, value, asset_fields, *, upload=False, extra_options=""):
    from srv.web.pages.messages.form_common import material_radio_group_html

    custom = value.startswith("asset/")
    radios = material_radio_group_html(
        f"{field}_source", (("default", "Default message"), ("asset", "Select an asset")),
        "asset" if custom else "default",
    )
    upload_html = (
        '<label class="row">Upload a custom replay prompt<input class="control" type="file" '
        'name="replay_prompt_upload" accept="audio/*,.wav,.mp3,.opus,.ogg,.m4a,.flac,.aac"></label>'
        if upload else ""
    )
    return f"""<div class="row sip-prompt">
<label class="check md-checkbox-container">
    <input type="checkbox" name="{field}" value="1"{' checked' if value else ''}>
    <span class="md-checkmark"></span><span class="md-checkbox-text">{h(label)}</span>
</label>
<div class="row" data-prompt-options{' hidden' if not value else ''}>
    {radios}
    <div class="row" data-prompt-asset{' hidden' if not custom else ''}>
        {asset_fields}
        {upload_html}
    </div>
    {extra_options}
</div>
</div>"""


def sip_number_form_html(values, error, submit_label, *, freepbx_destination=False):
    error_html = f'<div class="error">{h(error)}</div>' if error else ""
    trunk_options = f'<option value="{freepbx.DESTINATION_TRUNK_ID}">FreePBX</option>' if freepbx_destination else "".join(
        f'<option value="{h(row.get("id"))}"{" selected" if str(row.get("id")) == str(values.get("trunk_id") or "") else ""}>{h(siptrunks_row_name(row))}</option>'
        for row in sip_trunk_output_choices()
    )
    if not trunk_options:
        trunk_options = '<option value="">No compatible SIP trunks configured</option>'
    header_rows = "".join(
        f'<div class="header-row"><input class="control" name="header_name[]" placeholder="Header" value="{h(item.get("name"))}"><input class="control" name="header_value[]" placeholder="Value" value="{h(item.get("value"))}"><button class="button danger header-remove" type="button">-</button></div>'
        for item in values.get("headers") or [{"name": "", "value": ""}]
    )
    alert_options = "".join(
        f'<option value="{h(value)}"{" selected" if str(values.get("alert_info_mode") or "") == value else ""}>{h(label)}</option>'
        for value, label in (
            ("", "None"),
            ("ring-answer", "ring-answer"),
            ("intercom", "intercom"),
            ("answer-after-0", "answer-after=0"),
            ("alert-autoanswer", "info=alert-autoanswer"),
            ("auto-answer", "auto answer"),
            ("intercom-true", "intercom=true"),
            ("custom", "custom"),
        )
    )
    amd_options = "".join(
        f'<option value="{h(value)}"{" selected" if str(values.get("amd_action") or "hangup") == value else ""}>{h("Hang up and stop" if value == "hangup" else "Redial")}</option>'
        for value in ("hangup", "redial")
    )
    from srv.web.pages.messages.form_common import _audio_picker_options

    asset_names = [item["name"] for item in _audio_picker_options() if item.get("supported")]
    announcement_assets = "".join(
        sip_prompt_asset_select_html(field, label, values.get(field, ""), asset_names, placeholder="Use closest priority")
        for field, label, _ in SIP_ANNOUNCEMENT_TIERS
    )
    announcement = sip_number_prompt_html(
        "announcement_prompt", "Play an announcement before audio starts",
        values.get("announcement_prompt", ""), announcement_assets,
        extra_options=f"""<div class="row"><label for="sipAnnouncementDelay">Delay after announcement (secs)</label>
<input class="control short-control" type="number" min="0" max="3600" name="announcement_delay"
       id="sipAnnouncementDelay" value="{h(values.get('announcement_delay'))}"></div>""",
    )
    replay = sip_number_prompt_html(
        "replay_prompt", "Allow user to replay message (by pressing 1 within 15 seconds after audio ends)",
        values.get("replay_prompt", ""),
        sip_prompt_asset_select_html("replay_prompt", "Replay audio asset", values.get("replay_prompt", ""), asset_names),
        upload=True,
    )
    return f"""{error_html}<style>
#sipNumberForm [hidden] {{ display:none !important; }}
#sipNumberForm .md-radio-group {{ display:grid; gap:10px; }}
#sipNumberForm .md-radio-option {{ display:flex; align-items:center; gap:10px; cursor:pointer; }}
#sipNumberForm .md-radio-option input {{ appearance:none; width:20px; height:20px; margin:0; border:2px solid currentColor; border-radius:50%; }}
#sipNumberForm .md-radio-option input:checked {{ color:var(--ops-accent); background: radial-gradient(circle, currentColor 0 5px, transparent 6px); }}
#sipNumberForm .md-radio-indicator {{ display:none; }}
#sipNumberForm .md-checkbox-container input:checked ~ .md-checkmark {{ background:var(--ops-accent); border-color:var(--ops-accent); }}
#sipNumberForm .md-checkbox-container input:focus-visible ~ .md-checkmark {{ outline:2px solid var(--ops-accent); outline-offset:3px; }}
</style>
<form method="post" enctype="multipart/form-data" class="grid form-surface" id="sipNumberForm">
<div class="row"><label>Name</label><input class="control" name="name" value="{h(values.get("name"))}" required></div>
<div class="row"><label>SIP Trunk</label><select class="control" name="trunk_id" id="sipNumberTrunk" required>{trunk_options}</select></div>
<div class="row"><label>Number</label><input class="control" name="number" id="sipNumberDestination" value="{h(values.get("number"))}" required></div>
<div class="row"><label for="sipMessageAudience">Message Audience</label>
<select class="control short-control" id="sipMessageAudience" name="message_audience" aria-describedby="sipAudienceAutoHint sipAudienceHint">
<option value="internal">Internal (Main)</option>
<option value="public"{" selected" if values.get("message_audience") == "public" else ""}>Public</option>
</select>
<div class="hint" id="sipAudienceAutoHint" role="status" hidden><i class="fa-solid fa-circle-info" aria-hidden="true"></i> Switched to public since destination appears to be an outside number.</div>
<div class="hint" id="sipAudienceHint"></div></div>
<div class="row"><label>CID Number</label><input class="control" name="cid_number" value="{h(values.get("cid_number"))}"><div class="hint">Ensure this is correct for your configuration or calls may fail.</div></div>
<div class="row"><label>CNAM Caller ID Name</label><input class="control" name="cnam_name" value="{h(values.get("cnam_name"))}"><div class="hint">Some configurations may override the CNAM. CNAM is not sent over the PSTN, so it will only be shown internally.</div></div>
<label class="check md-checkbox-container"><input type="checkbox" name="allow_cid_override" value="1"{" checked" if values.get("allow_cid_override") == "1" else ""}><span class="md-checkmark"></span><span class="md-checkbox-text">Allow per-message CID Number override</span></label>
<label class="check md-checkbox-container"><input type="checkbox" name="allow_cnam_override" value="1"{" checked" if values.get("allow_cnam_override") == "1" else ""}><span class="md-checkmark"></span><span class="md-checkbox-text">Allow per-message CNAM Caller ID Name override</span></label>
<div class="row"><label>Mode</label><select class="control short-control" name="mode" id="sipNumberMode"><option value="page"{" selected" if values.get("mode") == "page" else ""}>Page</option><option value="telephone"{" selected" if values.get("mode") == "telephone" else ""}>Telephone</option></select></div>
<div class="notice" id="sipModeNotice">Use page mode when the call is automatically picked up. Such as by a paging zone controller, PBX page group, etc. This endpoint will behave like a speaker where the broadcast will not start until all endpoints in a group including this one is ready to receive the page.<br><br>Use telephone mode if this is calling a person(s). Such as when calling a cellphone, telephone, ring group, etc. In this mode, broadcast audio is sent independently of all other endpoints so that, for example, a user picking up the phone a long time after a broadcast begins can hear the full broadcast while speakers inside of a building can freely play and finish the broadcast in the meantime.</div>
<div class="row"><label>Alert-Info Header</label><select class="control" name="alert_info_mode" id="alertInfoMode">{alert_options}</select><div class="hint">Most VoIP systems are a Back-to-Back User Agent (B2BUA) by design and may require a dialplan or configuration change to allow Alert-Info headers to pass through.</div></div>
<div class="row" id="alertInfoCustomRow"><label>Custom Alert-Info Value</label><input class="control" name="alert_info_value" id="alertInfoValue" value="{h(values.get("alert_info_value"))}"></div>
<div id="telephoneOnly">
<div class="row"><label for="sipAnswerDelay">Answer delay (secs)</label>
<input class="control short-control" type="number" min="0" max="3600" name="answer_delay"
       id="sipAnswerDelay" value="{h(values.get("answer_delay"))}"></div>
{announcement}
{replay}
<div class="row"><label>Answer Timeout (seconds)</label><input class="control short-control" type="number" min="0" max="3600" name="answer_timeout" id="answerTimeout" value="{h(values.get("answer_timeout"))}"><div class="hint">US: <span id="ringsUs"></span> rings | UK/AU: <span id="ringsUk"></span> rings | ETSI: <span id="ringsEtsi"></span> rings</div></div>
<div class="row"><label>Answer Timeout Retries</label><input class="control short-control" type="number" min="0" max="8" name="answer_timeout_retry_limit" value="{h(values.get("answer_timeout_retry_limit"))}"></div>
<div class="row"><label>Answer Timeout Retry Delay (seconds)</label><input class="control short-control" type="number" min="5" max="60" name="answer_timeout_retry_delay" value="{h(values.get("answer_timeout_retry_delay"))}"></div>
<label class="check md-checkbox-container"><input type="checkbox" name="amd_enabled" value="1" id="amdEnabled"{" checked" if values.get("amd_enabled") == "1" else ""}><span class="md-checkmark"></span><span class="md-checkbox-text">Enable Answering Machine Detection</span></label>
<div id="amdOptions">
<div class="row"><label>If a machine answers</label><select class="control short-control" name="amd_action" id="amdAction">{amd_options}</select></div>
<div class="row" id="amdRetryLimitRow"><label>Answering Machine Retries</label><input class="control short-control" type="number" min="0" max="8" name="amd_retry_limit" value="{h(values.get("amd_retry_limit"))}"></div>
<div class="row" id="amdRetryDelayRow"><label>Answering Machine Retry Delay (seconds)</label><input class="control short-control" type="number" min="5" max="60" name="amd_retry_delay" value="{h(values.get("amd_retry_delay"))}"></div>
</div>
</div>
<details class="advanced"><summary>Advanced options</summary><div class="advanced-body">
<div class="row"><label>Custom SIP Headers</label><div id="sipHeaderRows" class="grid">{header_rows}</div><button class="button" id="addHeaderRow" type="button">+</button><div class="hint">Add headers in Header: Value form.</div></div>
</div></details>
<button class="button" type="submit">{h(submit_label)}</button>
</form>
<script>
const sipNumberMode = document.getElementById('sipNumberMode');
const telephoneOnly = document.getElementById('telephoneOnly');
const destination = document.getElementById('sipNumberDestination');
const audience = document.getElementById('sipMessageAudience');
const autoHint = document.getElementById('sipAudienceAutoHint');
const audienceHint = document.getElementById('sipAudienceHint');
const isOutsideNumber = () => destination.value.replace(/\\D/g, '').length >= 7;
let outside = isOutsideNumber();
function syncAudience() {{
  audienceHint.textContent = audience.value === 'public'
    ? 'Public versions of messages will be used when available'
    : 'The internal message will always be used';
}}
destination.addEventListener('input', () => {{
  const nextOutside = isOutsideNumber();
  if (nextOutside !== outside) {{
    const switched = nextOutside && audience.value !== 'public';
    if (nextOutside) audience.value = 'public';
    autoHint.hidden = !switched;
    outside = nextOutside;
    syncAudience();
  }}
}});
audience.addEventListener('change', () => {{
  autoHint.hidden = true;
  syncAudience();
}});
syncAudience();
const prompts = Array.from(telephoneOnly.querySelectorAll('.sip-prompt'));
function syncPrompts() {{
  prompts.forEach(prompt => {{
    const toggle = prompt.querySelector('input[type="checkbox"]');
    const options = prompt.querySelector('[data-prompt-options]');
    const asset = prompt.querySelector('[data-prompt-asset]');
    const visible = sipNumberMode.value === 'telephone' && toggle.checked;
    options.hidden = !visible;
    asset.hidden = !visible || prompt.querySelector('input[type="radio"]:checked').value !== 'asset';
    asset.querySelectorAll('input, select').forEach(input => {{ input.disabled = asset.hidden; }});
    options.querySelectorAll('input[type="number"]').forEach(input => {{ input.disabled = !visible; }});
  }});
}}
prompts.forEach(prompt => prompt.addEventListener('change', syncPrompts));
const alertInfoMode = document.getElementById('alertInfoMode');
const alertInfoCustomRow = document.getElementById('alertInfoCustomRow');
const answerTimeout = document.getElementById('answerTimeout');
const ringsUs = document.getElementById('ringsUs');
const ringsUk = document.getElementById('ringsUk');
const ringsEtsi = document.getElementById('ringsEtsi');
const amdEnabled = document.getElementById('amdEnabled');
const amdOptions = document.getElementById('amdOptions');
const amdAction = document.getElementById('amdAction');
const amdRetryLimitRow = document.getElementById('amdRetryLimitRow');
const amdRetryDelayRow = document.getElementById('amdRetryDelayRow');
const sipHeaderRows = document.getElementById('sipHeaderRows');
const addHeaderRow = document.getElementById('addHeaderRow');
function formatRings(seconds, cycle) {{
  const numeric = Number(seconds);
  if (!Number.isFinite(numeric) || numeric < 0) return '0';
  if (numeric === 0) return '\u221E';
  return (numeric / cycle).toFixed(1).replace(/\\.0$/, '');
}}
function syncRings() {{
  ringsUs.textContent = formatRings(answerTimeout.value, 6);
  ringsUk.textContent = formatRings(answerTimeout.value, 3);
  ringsEtsi.textContent = formatRings(answerTimeout.value, 5);
}}
function syncMode() {{
  const telephone = sipNumberMode.value === 'telephone';
  telephoneOnly.style.display = telephone ? 'grid' : 'none';
  document.getElementById('sipAnswerDelay').disabled = !telephone;
  syncPrompts();
}}
function syncAlertInfo() {{
  alertInfoCustomRow.style.display = alertInfoMode.value === 'custom' ? 'grid' : 'none';
}}
function syncAmd() {{
  const enabled = amdEnabled.checked;
  const showRedialOptions = enabled && amdAction.value === 'redial';
  amdOptions.style.display = enabled ? 'grid' : 'none';
  amdRetryLimitRow.style.display = showRedialOptions ? 'grid' : 'none';
  amdRetryDelayRow.style.display = showRedialOptions ? 'grid' : 'none';
}}
function bindHeaderButtons() {{
  document.querySelectorAll('.header-remove').forEach(button => {{
    button.onclick = () => {{
      const rows = Array.from(document.querySelectorAll('#sipHeaderRows .header-row'));
      if (rows.length <= 1) {{
        rows[0].querySelectorAll('input').forEach(input => input.value = '');
        return;
      }}
      button.closest('.header-row')?.remove();
    }};
  }});
}}
addHeaderRow.addEventListener('click', () => {{
  const row = document.createElement('div');
  row.className = 'header-row';
  row.innerHTML = '<input class="control" name="header_name[]" placeholder="Header"><input class="control" name="header_value[]" placeholder="Value"><button class="button danger header-remove" type="button">-</button>';
  sipHeaderRows.appendChild(row);
  bindHeaderButtons();
}});
answerTimeout.addEventListener('input', syncRings);
sipNumberMode.addEventListener('change', syncMode);
alertInfoMode.addEventListener('change', syncAlertInfo);
amdEnabled.addEventListener('change', syncAmd);
amdAction.addEventListener('change', syncAmd);
bindHeaderButtons();
syncMode();
syncAlertInfo();
syncAmd();
syncRings();
</script>"""


def sip_outbound_trunk_form_html(values, error, submit_label):
    error_html = f'<div class="error">{h(error)}</div>' if error else ""
    server_sections = []
    for index, server in enumerate(values.get("servers") or [], start=1):
        default_open = " open" if index == 1 else ""
        summary = f"SIP Server {index}"
        if index > 1:
            summary += " (Optional)"
        transport_options = "".join(
            f'<option value="{h(value)}"{" selected" if server.get("transport") == value else ""}>{h(label)}</option>'
            for value, label in (("dns", "DNS"), ("udp", "UDP"), ("tcp", "TCP"), ("tls", "TLS"))
        )
        server_required = " required" if index == 1 else ""
        server_sections.append(
            f"""<details class="advanced"{default_open}>
<summary>{h(summary)}</summary>
<div class="advanced-body">
<div class="row"><label>Server</label><input class="control server-host" data-index="{index}" name="server_{index}_host" value="{h(server.get("server"))}"{server_required}></div>
<div class="row"><label>Outbound Proxy (Optional)</label><input class="control" name="server_{index}_proxy" value="{h(server.get("outbound_proxy"))}"></div>
<div class="row"><label>Transport</label><input type="hidden" class="server-transport-auto" data-index="{index}" name="server_{index}_transport_auto" value="{h(server.get("transport_auto") or "0")}"><select class="control short-control server-transport" data-index="{index}" name="server_{index}_transport">{transport_options}</select></div>
<div class="row server-port-row" data-index="{index}"><label>Port</label><input class="control short-control server-port" data-index="{index}" type="number" min="1" max="65535" name="server_{index}_port" value="{h(server.get("port"))}"></div>
<div class="row"><label>Registration Expires (seconds)</label><input class="control short-control" type="number" min="60" max="86400" name="server_{index}_expires" value="{h(server.get("expires"))}"></div>
</div>
</details>"""
        )
    nat_options = "".join(
        f'<option value="{h(value)}"{" selected" if values.get("outbound_nat") == value else ""}>{h(label)}</option>'
        for value, label in (("auto", "Automatic"), ("yes", "Yes"), ("no", "No"))
    )
    return f"""{error_html}<form method="post" class="grid form-surface" id="sipOutboundTrunkForm">
<div class="row"><label>Name</label><input class="control" name="name" value="{h(values.get("name"))}" required></div>
<div class="row"><label>Username</label><input class="control" name="username" value="{h(values.get("username"))}" required></div>
<div class="row"><label>Password</label><input class="control" type="password" name="password" value="{h(values.get("password"))}" required></div>
<div class="row"><label>Caller ID Number</label><input class="control" name="callerid_number" value="{h(values.get("callerid_number"))}"></div>
<div class="row"><label>Caller ID Name</label><input class="control" name="callerid_name" value="{h(values.get("callerid_name"))}"></div>
<div class="row"><label>NAT</label><select class="control short-control" name="outbound_nat">{nat_options}</select></div>
<div class="notice">Add multiple servers for redundancy. Servers will be attempted from top down.</div>
{''.join(server_sections)}
<button class="button" type="submit">{h(submit_label)}</button>
</form>
<script>
let sipDnsLookupCounter = 0;
const sipDnsTimers = {{}};
function isIpLiteral(value) {{
  const raw = String(value || '').trim();
  if (!raw) return false;
  if (/^\\[[0-9a-f:.]+\\]$/i.test(raw)) return true;
  if (/^[0-9a-f:.]+$/i.test(raw) && raw.includes(':')) return true;
  return /^(25[0-5]|2[0-4]\\d|1\\d\\d|[1-9]?\\d)(\\.(25[0-5]|2[0-4]\\d|1\\d\\d|[1-9]?\\d)){{3}}$/.test(raw);
}}
function applyAutoTransport(select, transport) {{
  if (!select) return;
  select.dataset.autoApplying = '1';
  select.value = transport;
  syncOutboundServerRows();
  select.dataset.autoApplying = '0';
}}
function scheduleSipDnsLookup(index) {{
  const hostInput = document.querySelector('.server-host[data-index="' + index + '"]');
  const select = document.querySelector('.server-transport[data-index="' + index + '"]');
  const autoInput = document.querySelector('.server-transport-auto[data-index="' + index + '"]');
  if (!hostInput || !select || !autoInput || autoInput.value !== '1') {{
    syncOutboundServerRows();
    return;
  }}
  const host = hostInput.value.trim();
  if (sipDnsTimers[index]) window.clearTimeout(sipDnsTimers[index]);
  sipDnsTimers[index] = window.setTimeout(() => {{
    if (!host || isIpLiteral(host)) {{
      applyAutoTransport(select, 'udp');
      return;
    }}
    const token = String(++sipDnsLookupCounter);
    hostInput.dataset.lookupToken = token;
    fetch('/admin/sip-dns-check?host=' + encodeURIComponent(host), {{
      headers: {{ 'X-Requested-With': 'XMLHttpRequest' }}
    }})
      .then(response => response.ok ? response.json() : {{ ok: false, has_service_records: false }})
      .then(data => {{
        if (hostInput.dataset.lookupToken !== token || autoInput.value !== '1') return;
        applyAutoTransport(select, data && data.ok && data.has_service_records ? 'dns' : 'udp');
      }})
      .catch(() => {{
        if (hostInput.dataset.lookupToken !== token || autoInput.value !== '1') return;
        applyAutoTransport(select, 'udp');
      }});
  }}, 300);
}}
function syncOutboundServerRows() {{
  document.querySelectorAll('.server-transport').forEach(select => {{
    const index = select.dataset.index;
    const portRow = document.querySelector('.server-port-row[data-index="' + index + '"]');
    const portInput = document.querySelector('.server-port[data-index="' + index + '"]');
    const transport = select.value;
    portRow.style.display = transport === 'dns' ? 'none' : 'grid';
    if (transport === 'tls' && !portInput.value) portInput.value = '5061';
    if ((transport === 'udp' || transport === 'tcp') && !portInput.value) portInput.value = '5060';
    if (transport === 'tls' && portInput.value === '5060') portInput.value = '5061';
    if ((transport === 'udp' || transport === 'tcp') && portInput.value === '5061') portInput.value = '5060';
  }});
}}
document.querySelectorAll('.server-transport').forEach(select => {{
  select.addEventListener('change', () => {{
    if (select.dataset.autoApplying !== '1') {{
      const autoInput = document.querySelector('.server-transport-auto[data-index="' + select.dataset.index + '"]');
      if (autoInput) autoInput.value = '0';
    }}
    syncOutboundServerRows();
  }});
}});
document.querySelectorAll('.server-host').forEach(input => {{
  input.addEventListener('input', () => scheduleSipDnsLookup(input.dataset.index));
}});
syncOutboundServerRows();
document.querySelectorAll('.server-host').forEach(input => {{
  if (String(input.value || '').trim()) scheduleSipDnsLookup(input.dataset.index);
}});
</script>"""


def sip_endpoint_saved(request, page, user):
    if request.method == "POST":
        from flask import redirect

        query = urllib.parse.urlencode({**request.args, "sip_saved": "1"})
        return redirect(f"{request.path}?{query}", code=303)
    return page("Endpoint Saved", """
<script>
if (window.parent === window) {
  window.location.replace('/admin/manage-endpoints');
} else {
  window.parent.postMessage({type: 'ops-endpoint-saved'}, window.location.origin);
}
</script>
<p>Endpoint saved. <a href="/admin/manage-endpoints" target="_top">Return to Manage Endpoints</a>.</p>
""", "endpoints", user)


@contextlib.contextmanager
def sip_endpoint_write_lock():
    conn = get_dict_db_connection()
    lock_name = "ops-sip-endpoints-" + hashlib.sha256((DB_NAME or "").encode()).hexdigest()[:32]
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT GET_LOCK(%s, 5) AS acquired", (lock_name,))
            acquired = cur.fetchone()["acquired"] == 1
        yield acquired
    finally:
        conn.close()


def sip_output_destination_exists(trunk_id, number, mode, exclude_id=0):
    return bool(sip_query_all(
        f"SELECT id FROM `{SIP_OUTPUT_TABLE}` WHERE trunk_id=%s AND number=%s AND mode=%s AND id<>%s LIMIT 1",
        (trunk_id, number, mode, exclude_id),
    ))


def partitions():
    return sip_query_all("SELECT id,name FROM sip_partitions ORDER BY name")


def speakers():
    return sip_query_all(f"SELECT t.id,t.name,t.username,t.auth,t.status,t.device_kind,t.prov_template,t.prov_audio,t.prov_parent,t.prov_port,t.speaker_delay,t.answer_method,t.mute_mic,d.extension,d.intercom_only "
                         f"FROM `sip-trunks` t LEFT JOIN `{SIP_DIALPLAN_TABLE}` d ON d.speaker_id=t.id "
                         "WHERE t.speaker_delay IS NOT NULL ORDER BY t.name")


def sip_access(form):
    ids = set(form.getlist("access"))
    if not ids <= {str(p["id"]) for p in partitions()}:
        raise ValueError("Unknown partition.")
    return ",".join(sorted(ids))


def choice(name, value, label, checked):
    return (f'<label class="md-checkbox-container"><input type="checkbox" name="{name}" value="{h(value)}"'
            f'{" checked" if checked else ""}><span class="md-checkmark"></span><span>{h(label)}</span></label>')


def insert_access_fields(body, row):
    index = body.rfind("<button", 0, body.index("</form>"))
    return body[:index] + access_fields(row) + body[index:]


def partition_dropdown(field, selected, empty):
    rows = partitions()
    names = [p["name"] for p in rows if str(p["id"]) in selected]
    checks = "".join(choice(field, p["id"], p["name"], str(p["id"]) in selected) for p in rows)
    return f"""<details class="dropdown-checklist sip-partitions" data-empty="{h(empty)}">
<summary>{h(", ".join(names) or empty)}</summary>
<div class="dropdown-panel" onchange="const d=this.closest('details');d.querySelector('summary').textContent=Array.from(this.querySelectorAll('input:checked'),e=>e.closest('label').textContent.trim()).join(', ')||d.dataset.empty">{checks}</div>
</details>"""


def access_fields(row):
    selected = row.getlist("access") if hasattr(row, "getlist") else (row.get("partition_ids") or "").split(",")
    enabled = row.get("direct_media") if hasattr(row, "getlist") else row.get("direct_media", 1)
    direct = choice("direct_media", "1", "Direct media", enabled)
    return f'<div class="row">{direct}<span class="hint">Allow local two-party calls to send RTP directly between endpoints.</span></div><div class="row"><label>Inbound partitions</label>{partition_dropdown("access", selected, "Any partition")}<span class="hint">Leave all unchecked for access to any partition.</span></div>'


def route_values(form, prefix=""):
    selected = list(dict.fromkeys(form.getlist(prefix + "partition_id"))) or ["1"]
    priority = int(form.get(prefix + "priority", 0))
    if not set(selected) <= {str(p["id"]) for p in partitions()} or not -2147483648 <= priority <= 2147483647:
        raise ValueError("Choose valid partitions and priority.")
    return selected, priority


def route_exists(number, selected, priority, exclude=0):
    return sip_query_all(f"SELECT id FROM `{SIP_DIALPLAN_TABLE}` WHERE extension=%s AND FIND_IN_SET(partition_id,%s) "
                         "AND (priority=%s OR `trigger` LIKE 'nightringer:%%') AND id<>%s AND COALESCE(parent_id,0)<>%s",
                         (number, ",".join(selected), priority, exclude, exclude or -1))


def save_route(cur, selected, priority, name, extension, group, trigger, passcode, speaker_id=None, key=None):
    table = f"`{SIP_DIALPLAN_TABLE}`"
    fields = (selected[0], priority, name, extension, group or None, trigger, passcode or None, speaker_id)
    if key:
        cur.execute(f"DELETE FROM {table} WHERE parent_id=%s", (key,))
        cur.execute(f"UPDATE {table} SET partition_id=%s,priority=%s,name=%s,extension=%s,`group`=%s,"
                    "`trigger`=%s,passcode=%s,speaker_id=%s WHERE id=%s", (*fields, key))
    else:
        cur.execute(f"INSERT INTO {table} (partition_id,priority,name,extension,`group`,`trigger`,passcode,speaker_id) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)", fields)
        key = cur.lastrowid
    for partition in selected[1:]:
        cur.execute(f"INSERT INTO {table} (partition_id,priority,name,extension,`group`,`trigger`,passcode,parent_id) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)", (partition, *fields[1:-1], key))
    return key


@contextlib.contextmanager
def dialplan_write():
    with get_dict_db_connection() as conn, conn.cursor() as cur:
        before = provisioning.dialplan_snapshot(conn)
        yield cur
        if before:
            after = provisioning.dialplan_snapshot(conn)
            for key, (username, patterns) in before.items():
                if key in after and after[key] != (username, patterns):
                    cur.execute("UPDATE `sip-trunks` SET prov_sync_due=0,prov_sync_user=COALESCE(prov_sync_user,%s) "
                                "WHERE id=%s AND prov_token=%s", (username, *key))
        conn.commit()


def execute_dialplan_change(sql, params):
    with dialplan_write() as cur:
        cur.execute(sql, params)


def write_route(*args):
    with dialplan_write() as cur:
        save_route(cur, *args)


def route_fields(row, prefix=""):
    if hasattr(row, "getlist"):
        selected = row.getlist(prefix + "partition_id")
    elif "selected_partitions" in row:
        selected = row["selected_partitions"]
    else:
        selected = [str(row.get("partition_id", 1))]
        if row.get("id"):
            selected.extend(str(p["partition_id"]) for p in sip_query_all(
                f"SELECT partition_id FROM `{SIP_DIALPLAN_TABLE}` WHERE parent_id=%s AND extension=%s", (row["id"], row["extension"])))
    return f"""<div class="row"><label>Partitions</label>{partition_dropdown(prefix + "partition_id", selected, "Default partition")}</div>
<div class="row"><label>Priority</label><input class="control" type="number" name="{prefix}priority" value="{h(row.get(prefix+'priority', row.get('priority', 0)))}" required>
<span class="hint">Higher numbers are tried first.</span></div>"""


def speaker_options(row, phone=False):
    from sip.intercom import AUTO_METHODS
    method = row.get("answer_method") or "combined"
    enabled = row.get("auto_answer") if hasattr(row, "getlist") else row.get("answer_method")
    from sip.intercom import speaker_headers
    options = []
    for key in AUTO_METHODS:
        def label(mute):
            return h(" + ".join(f"{item['name']}: {item['value']}" for item in speaker_headers(key, mute)))
        selected = " selected" if key == method else ""
        muted = "" if phone else f' data-muted="{label(True)}"'
        options.append(f'<option value="{key}"{selected}{muted}>{label(False)}</option>')
    options = "".join(options)
    if phone:
        return f"""<div class="row"><label for="answerMethod">Broadcast auto-answer header</label>
<select class="control" style="min-width:0;max-width:100%" id="answerMethod" name="answer_method">{options}</select>
<span class="hint">Broadcasts request auto-answer. Calls to the extension ring normally.</span></div>"""
    return f"""{choice("auto_answer",1,"Request endpoint to auto answer call",enabled)}
<div id="answerOptions"{" hidden" if not enabled else ""}><div class="row">
<label for="answerMethod">Auto answer method</label>
<select class="control" style="min-width:0;max-width:100%" id="answerMethod" name="answer_method">{options}</select>
<div class="hint" style="overflow-wrap:anywhere" id="headerPreview"></div></div></div>
{choice("mute_mic",1,"Request endpoint to mute microphone",row.get("mute_mic"))}
<script>
const answerBox=document.querySelector('[name=auto_answer]'), method=document.getElementById('answerMethod');
const muteBox=document.querySelector('[name=mute_mic]');
function updateAnswer() {{
  document.getElementById('answerOptions').hidden=!answerBox.checked;
  const option=method.selectedOptions[0];
  document.getElementById('headerPreview').textContent=muteBox.checked?option.dataset.muted:option.textContent;
}}
answerBox.onchange=method.onchange=muteBox.onchange=updateAnswer;updateAnswer();
</script>"""


def remove_speaker_route(cur, key):
    cur.execute(f"SELECT id FROM `{SIP_DIALPLAN_TABLE}` WHERE speaker_id=%s", (key,))
    route = cur.fetchone()
    if route:
        cur.execute(f"DELETE FROM `{SIP_DIALPLAN_TABLE}` WHERE id=%s OR parent_id=%s", (route["id"], route["id"]))


def intercom_value(form):
    ids = set(form.getlist("recipient"))
    if not ids or not ids <= {str(r["id"]) for r in speakers() if r["prov_port"] != 0}:
        raise ValueError("Select at least one SIP speaker.")
    result = ("private:" if form.get("isolate") else "open:") + ",".join(sorted(ids))
    if len(result) > 2038:
        raise ValueError("Too many recipients.")
    return result


def manual_bell_choices(user):
    from srv.web.app import ensure_bell_schema, filter_bell_schedule_rows_for_user, visible_asset_paths_for_user
    ensure_bell_schema()
    schedules = filter_bell_schedule_rows_for_user(user, sip_query_all("SELECT id,name FROM bell_schedules ORDER BY name"))
    assets = [path.name for path in visible_asset_paths_for_user(user) if path.suffix.lower() in {".wav",".mp3",".ogg"}]
    return {str(row["id"]):row["name"] for row in schedules}, assets


def manual_bell_value(form, user):
    schedules, assets = manual_bell_choices(user)
    schedule = form.get("bell_schedule")
    sound = form.get("bell_sound","")
    if schedule not in schedules or sound and sound not in assets:
        raise ValueError("Choose an available bell schedule and sound.")
    return f"{schedule}:{int(bool(form.get('bell_loop')))}:{sound}"


def manual_bell_fields(values, request, user):
    schedules, assets = manual_bell_choices(user)
    data = str(values.get("trigger","")).split(":",3)
    schedule, loop, sound = data[1:] if len(data)==4 and data[0]=="manualbell" else ("","0","")
    if request.method == "POST":
        schedule, sound = request.form.get("bell_schedule"), request.form.get("bell_sound")
        loop = request.form.get("bell_loop")
    options = "".join(f'<option value="{key}"{" selected" if schedule==key else ""}>{h(name)}</option>' for key,name in schedules.items())
    files = "".join(f'<option value="{h(file)}"{" selected" if sound==file else ""}>{h(file)}</option>' for file in assets)
    return f"""<section id="bellOptions" hidden><div class="grid">
<div class="row"><label>Bell schedule</label><select class="control" name="bell_schedule"><option value="">Choose a schedule</option>{options}</select></div>
<div class="row"><label>Sound</label><select class="control" name="bell_sound"><option value="">Default Bell Sound</option>{files}</select></div>
{choice("bell_loop",1,"Loop until hangup",loop=="1")}</div></section>"""


def extension_form(values, request, button, user):
    values["bell_fields"] = manual_bell_fields(values, request, user)
    if request.method == "POST":
        values.update(selected_partitions=request.form.getlist("partition_id"),
                      priority=request.form.get("priority", "0"),
                      recipient=",".join(request.form.getlist("recipient")),
                      isolate=request.form.get("isolate"))
    return (f'<form method="post" class="grid form-surface" id="dialplanForm">{sip_dialplan_fields(values, user)}'
            f'<button class="button" type="submit">{button}</button></form>')


def routing_fields(row):
    _, _, arg = str(row.get("trigger", "")).partition(":")
    mode, _, ids = arg.partition(":") if row.get("trigger_type") == "intercom" else ("", "", "")
    if "recipient" in row:
        ids = row["recipient"]
        mode = "private" if row.get("isolate") else "open"
    checks = "".join(choice("recipient", r["id"], f'{r["name"]} ({r["username"]})', str(r["id"]) in ids.split(",")) for r in speakers() if r["prov_port"] != 0)
    isolate = choice("isolate", 1, "Do not allow recipients to hear each other", mode == "private")
    return route_fields(row) + f'<section id="intercomOptions" hidden><div class="row"><label>Recipients</label><div class="sip-choices">{checks or "Add a SIP speaker first."}</div>{isolate}</div></section>'


def remove_speaker_from_broadcast_groups(cur, key, module):
    tokens = {f"{module}/speaker-{key}", f"{module}/{key}"}
    cur.execute("SELECT COLUMN_NAME AS field_name FROM information_schema.columns "
                "WHERE table_schema=DATABASE() AND table_name='groups' AND column_name IN ('members','monitor_members')")
    available = {row["field_name"] for row in cur.fetchall()}
    for column in ("members", "monitor_members"):
        if column not in available:
            continue
        cur.execute(f"SELECT id,`{column}` FROM `groups` WHERE `{column}` LIKE %s FOR UPDATE", (f"%{module}/%",))
        for group in cur.fetchall():
            members = re.split(r"[\s,]+", group[column].strip())
            if tokens.intersection(members):
                remaining = ",".join(member for member in members if member and member not in tokens)
                cur.execute(f"UPDATE `groups` SET `{column}`=%s WHERE id=%s", (remaining, group["id"]))


def remove_sip_device_routes(cur, key, module=None):
    cur.execute(f"SELECT id FROM `{SIP_DIALPLAN_TABLE}` WHERE `trigger` LIKE 'intercom:%%' "
                "AND FIND_IN_SET(%s,SUBSTRING_INDEX(`trigger`,':',-1)) AND speaker_id IS NULL AND parent_id IS NULL", (key,))
    if cur.fetchone():
        raise ValueError("Remove this endpoint from intercom extensions first.")
    remove_speaker_route(cur, key)
    if module:
        remove_speaker_from_broadcast_groups(cur, key, module)


def delete_sip_device(cur, key, module=None):
    remove_sip_device_routes(cur, key, module)
    cur.execute("DELETE FROM `sip-trunks` WHERE id=%s", (key,))


def save_ata_ports(cur, key, fields, extensions, partitions, priority, intercom_only, reset_credentials):
    name, username, _, delay, direct, access, method, mute, kind = fields
    cur.execute("SELECT id,prov_port FROM `sip-trunks` WHERE prov_parent=%s ORDER BY prov_port FOR UPDATE", (key,))
    existing = {port["prov_port"]: port["id"] for port in cur.fetchall()}
    assigned = {port: extension for port, extension in enumerate(extensions, 1) if extension}
    for port in existing.keys() - assigned.keys():
        delete_sip_device(cur, existing[port], DEVICE_MODULE[kind])
    ids = {port: existing[port] for port in existing.keys() & assigned.keys()}
    if 1 in assigned:
        ids[1] = key
        cur.execute("UPDATE `sip-trunks` SET prov_port=1 WHERE id=%s", (key,))
    else:
        remove_sip_device_routes(cur, key, DEVICE_MODULE[kind])
        cur.execute("UPDATE `sip-trunks` SET prov_port=0,password=NULL,prov_rotate_after=NULL,"
                    "prov_grace=NULL,prov_grace_until=NULL WHERE id=%s", (key,))
    routes = {}
    for port, trunk_id in ids.items():
        cur.execute(f"SELECT id,extension,passcode FROM `{SIP_DIALPLAN_TABLE}` WHERE speaker_id=%s", (trunk_id,))
        route = cur.fetchone() or {}
        routes[port] = route
        if route and route["extension"] != assigned[port]:
            cur.execute(f"UPDATE `{SIP_DIALPLAN_TABLE}` SET extension=%s WHERE id=%s OR parent_id=%s",
                        (f'~{route["id"]}', route["id"], route["id"]))
    for port, extension in assigned.items():
        port_name = name if port == 1 else f"{name} (FXS port {port})"
        trunk_id = ids.get(port)
        if port > 1 and trunk_id:
            cur.execute("UPDATE `sip-trunks` SET name=%s,speaker_delay=%s,direct_media=%s,partition_ids=%s WHERE id=%s",
                        (port_name, delay, direct, access, trunk_id))
            if reset_credentials:
                cur.execute("UPDATE `sip-trunks` SET password=NULL,prov_rotate_after=NULL,prov_grace=NULL,prov_grace_until=NULL "
                            "WHERE id=%s", (trunk_id,))
        elif port > 1:
            port_user = f"{username}-{port}"
            cur.execute("SELECT id FROM `sip-trunks` WHERE username=%s", (port_user,))
            if cur.fetchone():
                raise ValueError(f"The SIP username for FXS port {port} is already in use.")
            cur.execute("INSERT INTO `sip-trunks` (name,username,speaker_delay,direct_media,partition_ids,"
                        "answer_method,mute_mic,device_kind,auth,trunk_type,ipaddr,prov_parent,prov_port) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'USERPASS','INBOUND_AUTH','0.0.0.0',%s,%s)",
                        (port_name, port_user, delay, direct, access, method, mute, kind, key, port))
            trunk_id = cur.lastrowid
        route = routes.get(port, {})
        save_route(cur, partitions, priority, port_name, extension, None, f"intercom:open:{trunk_id}",
                   route.get("passcode"), trunk_id, route.get("id"))
        cur.execute(f"UPDATE `{SIP_DIALPLAN_TABLE}` SET intercom_only=%s WHERE speaker_id=%s", (intercom_only, trunk_id))
        if intercom_only:
            remove_speaker_from_broadcast_groups(cur, trunk_id, DEVICE_MODULE[kind])


def save_speaker(form, row, username, name, kind="speaker", template_id=None, root_url=None):
    console = kind in {"phone", "consoleata"}
    if console and (not form.get("auto") or username != form.get("extension","").strip()
                    or not re.fullmatch(r"[0-9]{1,100}", username or "")):
        raise ValueError("A console requires a numeric extension.")
    delay = 0 if console else int(form.get("delay") or 0)
    password = form.get("password") or row.get("password")
    token = None
    port_extensions = None
    if template_id:
        import secrets
        template = provisioning.templates().get(template_id)
        if not template or template["kind"] != kind:
            raise ValueError("Provisioning module unavailable.")
        mac, config = template["parse"](form)
        if kind == "ata" and template.get("port_extensions"):
            port_extensions = json.loads(config)["extensions"]
        token = row.get("prov_token")
        password = None
        if not token or mac != row.get("prov_mac"):
            token = secrets.token_hex(16)
    elif row.get("prov_template"):
        raise ValueError("Cannot convert a provisioned device to a manual device.")
    if (not template_id and (not password or not password.strip() or len(password) > 255)) or not 0 <= delay <= 10:
        raise ValueError("Enter a password and a delay from 0 to 10 seconds.")
    from sip.intercom import AUTO_METHODS
    auto_answer = kind == "phone" or (kind == "speaker" and form.get("auto_answer"))
    method = (form.get("answer_method") or "combined") if auto_answer else ""
    if method and method not in AUTO_METHODS:
        raise ValueError("Select an auto answer method.")
    mute = int(kind == "speaker" and bool(form.get("mute_mic")))
    access = sip_access(form)
    direct = int(bool(form.get("direct_media")))
    if port_extensions is not None or form.get("auto"):
        partition, priority = route_values(form)
    if port_extensions is None and form.get("auto"):
        number = form.get("extension", "").strip()
        if not re.fullmatch(r"[0-9*#]{1,100}", number):
            raise ValueError("Enter an extension using digits, * or #.")
    with dialplan_write() as cur:
        cur.execute("SELECT id FROM `sip-trunks` WHERE username=%s AND id<>%s", (username, row.get("id",0)))
        if cur.fetchone():
            raise ValueError("This username is already assigned to another device or trunk.")
        if token and row:
            cur.execute("SELECT prov_token,password,name,answer_method,prov_template,prov_config,prov_root,prov_key_codes,"
                        "prov_sip_target FROM `sip-trunks` WHERE id=%s FOR UPDATE", (row["id"],))
            current = cur.fetchone()
            if not current or current["prov_token"] != row.get("prov_token"):
                raise ValueError("The provisioning details changed. Reopen the device.")
            if template.get("lock_model") and json.loads(current["prov_config"])["model"] != json.loads(config)["model"]:
                raise ValueError("The model cannot be changed after provisioning.")
            if token == current["prov_token"]:
                password = current["password"]
        if token:
            cur.execute("SELECT id FROM `sip-trunks` WHERE prov_mac=%s AND id<>%s", (mac, row.get("id",0)))
            if cur.fetchone():
                raise ValueError("This MAC address is already assigned to another device.")
        fields = (name, username, password, delay, direct, access, method, mute, kind)
        if row:
            key = row["id"]
            cur.execute("UPDATE `sip-trunks` SET name=%s,username=%s,password=%s,speaker_delay=%s,direct_media=%s,"
                        "partition_ids=%s,answer_method=%s,mute_mic=%s,device_kind=%s WHERE id=%s", (*fields, key))
        else:
            cur.execute("INSERT INTO `sip-trunks` (name,username,password,speaker_delay,direct_media,partition_ids,"
                        "answer_method,mute_mic,device_kind,auth,trunk_type,ipaddr) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'USERPASS','INBOUND_AUTH','0.0.0.0')", fields)
            key = cur.lastrowid
        if token:
            if token != row.get("prov_token"):
                cur.execute("UPDATE `sip-trunks` SET prov_sip_target=NULL,prov_peer=NULL,prov_rotate_after=NULL,prov_grace=NULL,prov_grace_until=NULL,prov_push=NULL,prov_audio=NULL,prov_sync_user=NULL,prov_sync_due=NULL WHERE id=%s", (key,))
            codes = provisioning.phone_key_codes(form, config, current["prov_key_codes"] if row else None) if console else None
            if (row and token == current["prov_token"] and template.get("check_sync")
                    and (password or (port_extensions and current["prov_sip_target"]))):
                previous = (current["name"], current["answer_method"], current["prov_template"],
                            current["prov_config"], current["prov_root"], current["prov_key_codes"])
                if previous != (name, method, template_id, config, root_url, codes):
                    cur.execute("UPDATE `sip-trunks` SET prov_sync_due=0,prov_sync_user=COALESCE(prov_sync_user,username) "
                                "WHERE id=%s", (key,))
            cur.execute("UPDATE `sip-trunks` SET prov_mac=%s,prov_token=%s,prov_config=%s,prov_template=%s,prov_root=%s,prov_key_codes=%s WHERE id=%s",
                        (mac, token, config, template_id, root_url, codes, key))
        if port_extensions is not None:
            save_ata_ports(cur, key, fields, port_extensions, partition, priority,
                           int(bool(form.get("intercom_only"))), token != row.get("prov_token"))
        elif form.get("auto"):
            cur.execute(f"SELECT id,passcode FROM `{SIP_DIALPLAN_TABLE}` WHERE speaker_id=%s", (key,))
            route = cur.fetchone() or {}
            primary_id = save_route(cur, partition, priority, name, number, None, f"intercom:open:{key}",
                       route.get("passcode"), key, route.get("id"))
            if console and form.get("alternate"):
                alternate = form.get("alt_extension", "").strip()
                if alternate == number or not re.fullmatch(r"[0-9*#]{1,100}", alternate):
                    raise ValueError("Enter a different alternate extension using digits, * or #.")
                alt_partitions, alt_priority = route_values(form, "alt_")
                for part in alt_partitions:
                    cur.execute(f"INSERT INTO `{SIP_DIALPLAN_TABLE}` (partition_id,priority,name,extension,`trigger`,passcode,parent_id) "
                                "VALUES (%s,%s,%s,%s,%s,%s,%s)", (part,alt_priority,name,alternate,f"intercom:open:{key}",route.get("passcode"),primary_id))
            intercom_only = int(kind == "consoleata" or bool(form.get("intercom_only")))
            cur.execute(f"UPDATE `{SIP_DIALPLAN_TABLE}` SET intercom_only=%s WHERE speaker_id=%s", (intercom_only, key))
            if intercom_only:
                remove_speaker_from_broadcast_groups(cur, key, DEVICE_MODULE[kind])
        else:
            remove_speaker_route(cur, key)
    return token


def sip_registration_confirmation(request, page, user, title, name, username, secret, kind):
    from srv.web import password_field
    from sip.index import sip_server
    host = urllib.parse.urlsplit(request.host_url).hostname
    enabled, port = sip_server.get_settings()
    transports = [f"UDP / TCP port {port}"] if enabled else []
    if str(sip_server.read_setting("enable_secure_sip")) == "1":
        transports.append(f"TLS port {sip_server.read_setting('secure_sip_port') or 5061}")
    info = ", ".join(transports) or "Enable a SIP listener in server settings before registering."
    credential = password_field.standalone(secret, readonly=True)
    body = f"""<div class="grid surface"><strong>{h(name)} added</strong>
<p>Use these SIP registration settings on the device.</p>
<dl class="sip-details"><dt>Server</dt><dd>{h(host)}</dd><dt>Transport</dt><dd>{h(info)}</dd>
<dt>{"Extension / Auth ID" if kind == "phone" else "Username / Auth ID"}</dt><dd>{h(username)}</dd><dt>Password</dt><dd>{credential}</dd></dl>
<button onclick="parent.postMessage({{type:'ops-endpoint-saved'}},location.origin)">Done</button></div>"""
    response = page(title, sip_form_frame(body), "endpoints", user)
    response.headers["Cache-Control"] = "no-store"
    return response


def manage_sip_device(kind, key, action, request, page, user, template_id=None):
    import secrets
    from flask import session
    partition = kind == "partition"
    console = kind in {"phone","consoleata"}
    title = "Partition" if partition else DEVICE_LABEL[kind]
    table = "sip_partitions" if partition else "`sip-trunks`"
    row = {}
    if key:
        rows = sip_query_all(f"SELECT * FROM {table} WHERE id=%s", (key,))
        if not rows or (not partition and (rows[0]["speaker_delay"] is None or rows[0]["device_kind"] != kind)):
            return page(title, "Endpoint not found.", "endpoints", user, status=404)
        row = rows[0]
        if partition and freepbx.enabled() and row.get("name", "").casefold() == freepbx.PARTITION.casefold():
            return page(title, "This partition is managed by the FreePBX integration.", "endpoints", user, status=409)
        if row.get("prov_parent"):
            if action == "delete":
                return page(title, "To remove this port, edit the ATA and clear its extension.", "endpoints", user, status=400)
            key = str(row["prov_parent"])
            parents = sip_query_all("SELECT * FROM `sip-trunks` WHERE id=%s AND device_kind='ata'", (key,))
            if not parents:
                return page(title, "ATA not found.", "endpoints", user, status=404)
            row = parents[0]
        template_id = row.get("prov_template")
    template = provisioning.templates().get(template_id) if template_id else None
    per_port = kind == "ata" and template and template.get("port_extensions")
    if template_id and action != "delete":
        if not template or template["kind"] != kind:
            return page(title, "Enable the endpoint provisioning module to edit this device.", "endpoints", user, status=409)
        title = template["label"]
    form = request.form
    name = form.get("name", row.get("name", "")).strip()
    username = row.get("username")
    session_key = f"new_sip_{kind}"
    if console:
        if request.method == "POST" and action != "delete":
            username = form.get("extension","").strip()
    elif not partition and not key:
        if request.method == "GET":
            prefix = "ATA-" if kind == "ata" else "ipspk-"
            while True:
                username = f"{prefix}{secrets.randbelow(100000000):08d}"
                if not sip_query_all("SELECT id FROM `sip-trunks` WHERE username=%s", (username,)):
                    break
            session[session_key] = username
        else:
            username = session.get(session_key)
    error = ""
    notice = ""
    if request.method == "POST":
        try:
            if form.get("device_action") and key and action == "edit" and template:
                action_id = form["device_action"]
                device_action = template.get("device_actions", {}).get(action_id)
                if device_action is None:
                    raise ValueError("Unsupported device action.")
                provisioning.request_sync(key, device_action=action_id)
                notice = device_action.get("notice", "")
            elif form.get("reprovision") and key and action == "edit" and template and template.get("check_sync"):
                provisioning.request_sync(key)
                notice = "Reprovision request sent to the ATA." if per_port else "Reprovision request sent to the phone."
            elif action == "delete":
                if partition:
                    if key == "1" or sip_query_all("SELECT id FROM sip_outbound_routes WHERE FIND_IN_SET(%s,partition_ids)", (key,)) or sip_query_all(f"SELECT id FROM `{SIP_DIALPLAN_TABLE}` WHERE partition_id=%s UNION SELECT id FROM `sip-trunks` WHERE FIND_IN_SET(%s,partition_ids)", (key,key)):
                        raise ValueError("The default partition and partitions in use cannot be deleted.")
                    sip_execute("DELETE FROM sip_partitions WHERE id=%s", (key,))
                else:
                    with dialplan_write() as cur:
                        cur.execute("SELECT id FROM `sip-trunks` WHERE id=%s FOR UPDATE", (key,))
                        cur.execute("SELECT id FROM `sip-trunks` WHERE prov_parent=%s ORDER BY prov_port FOR UPDATE", (key,))
                        for port in cur.fetchall():
                            delete_sip_device(cur, port["id"], DEVICE_MODULE[kind])
                        delete_sip_device(cur, key, DEVICE_MODULE[kind] if kind == "ata" and template_id else None)
            elif not name or len(name) > 100:
                raise ValueError("Enter a name of up to 100 characters.")
            elif partition:
                if freepbx.enabled() and name.casefold() == freepbx.PARTITION.casefold():
                    raise ValueError("FreePBX is reserved for the FreePBX integration.")
                if key:
                    sip_execute("UPDATE sip_partitions SET name=%s WHERE id=%s", (name,key))
                else:
                    sip_execute("INSERT INTO sip_partitions (name) VALUES (%s)", (name,))
            else:
                if not console and (not username or (not key and username != form.get("username"))):
                    raise ValueError("Reopen the form to get a new username.")
                token = save_speaker(form, row, username, name, kind, template_id, request.url_root)
                if token and token != row.get("prov_token"):
                    session.pop(session_key, None)
                    heading = h(name) if per_port else f"{h(name)} · {h(username)}"
                    body = f"""<div class="grid surface"><strong>{heading}</strong>
{provisioning.urls(request, template)}
<button onclick="parent.postMessage({{type:'ops-endpoint-saved'}},location.origin)">Done</button></div>"""
                    response = page(title, sip_form_frame(body), "endpoints", user)
                    response.headers["Cache-Control"] = "no-store"
                    return response
                if not key:
                    session.pop(session_key, None)
                    return sip_registration_confirmation(request, page, user, title, name, username, form["password"], kind)
            if not notice:
                return sip_endpoint_saved(request, page, user)
        except ValueError as exc:
            error = str(exc)
        except pymysql.IntegrityError:
            error = "Partition name already exists." if partition else "That extension and priority already exist in this partition."
    body = '<form class="grid surface" method="post">'
    if notice:
        body += f'<div role="status" class="success">{h(notice)}</div>'
    if error:
        body += f'<div class="error" role="alert">{h(error)}</div>'
    if action == "delete":
        detail = "<p>This also removes the ATA's port extensions.</p>" if kind == "ata" and template_id else ""
        body += f'<p>Delete {h(name)}?</p>{detail}<button class="danger">Delete</button>'
    else:
        body += f'<div class="row"><label>Name</label><input class="control" name="name" value="{h(name)}" maxlength="100" required></div>'
        if not partition:
            if key and per_port:
                routes = sip_query_all(
                    f"SELECT d.* FROM `{SIP_DIALPLAN_TABLE}` d JOIN `sip-trunks` t ON t.id=d.speaker_id "
                    "WHERE t.id=%s OR t.prov_parent=%s ORDER BY t.prov_port,t.id", (key, key))
            else:
                routes = sip_query_all(f"SELECT * FROM `{SIP_DIALPLAN_TABLE}` WHERE speaker_id=%s", (key,)) if key else []
            route = form or (routes[0] if routes else {})
            auto = form.get("auto") if form else not key or routes
            auto_control = '<input type="hidden" name="auto" value="1">' if console else choice("auto",1,"Add Intercom Extension",auto)
            if kind == "consoleata":
                exclude = '<span class="hint">ATA consoles cannot receive broadcasts.</span>'
                delay_control = ""
            else:
                exclude = choice("intercom_only", 1, "Don't make available to recipient groups for broadcasts (For using endpoint for intercom only)", route.get("intercom_only"))
                exclude += '<span class="hint">Enabling this removes the device from existing broadcast and monitor groups.</span>'
                delay = form.get("delay", row.get("speaker_delay", 0))
                delay_control = f'<div class="row"><label>Answer delay (seconds)</label><input class="control" type="number" min="0" max="10" name="delay" value="{h(delay)}"></div>'
            extension_control = f'<div class="row"><label>Extension</label><input class="control" name="extension" value="{h(route.get("extension",""))}" required></div>'
            if kind == "phone":
                body += extension_control
                extension_control = ""
                delay_control = ""
            elif per_port:
                body += f'<input type="hidden" name="username" value="{h(username or "")}">'
                extension_control = auto_control = ""
            else:
                body += f'<div class="row"><label>Username</label><input class="control" name="username" value="{h(username or "")}" readonly></div>'
            from srv.web import password_field
            if template:
                public = {k: row.get(k) for k in ("name","username","prov_config","prov_mac")}
                if console:
                    public["protected_keys"] = tuple(json.loads(row.get("prov_key_codes") or "{}"))
                    public["bell_choices"] = manual_bell_choices(user)
                body += template["fields"](request, public, choice)
                if row.get("prov_token"):
                    body += provisioning.urls(request, template)
                    if template.get("check_sync"):
                        body += '<span class="hint">Reprovisioning applies the last saved settings.</span>'
            else:
                secret = form.get("password") or row.get("password") or ""
                if not key and not secret:
                    secret = password_field.create_generated_password()
                password_control = password_field.standalone(secret)
                body += f'<div class="row"><label for="password">Password</label>{password_control}</div>'
            body += f"""
{access_fields(form or row)}
{speaker_options(form or row, phone=kind == "phone") if kind in ("speaker","phone") else ""}
{delay_control}
{auto_control}
<fieldset style="border:0;padding:0;margin:0"><div class="grid">{extension_control}{route_fields(route)}
{exclude}</div></fieldset>"""
            if console:
                aliases = sip_query_all(f"SELECT * FROM `{SIP_DIALPLAN_TABLE}` WHERE parent_id=%s AND extension<>%s",
                                        (routes[0]["id"],routes[0]["extension"])) if routes else []
                alt = {"selected_partitions":[str(r["partition_id"]) for r in aliases] or ["1"],
                       "alt_priority":aliases[0]["priority"] if aliases else 0}
                enabled = form.get("alternate") if form else bool(aliases)
                value = form.get("alt_extension", aliases[0]["extension"] if aliases else "")
                body += choice("alternate",1,"Add alternate extension",enabled)
                body += f"""<fieldset id="alternateFields" style="border:0;padding:0;margin:0" hidden disabled>
<div class="grid"><div class="row"><label>Alternate extension</label>
<input class="control" name="alt_extension" value="{h(value)}" required></div>
{route_fields(form or alt, "alt_")}</div></fieldset>
<script>(()=>{{const box=document.querySelector('[name=alternate]'),fields=document.getElementById('alternateFields');
box.onchange=()=>fields.hidden=fields.disabled=!box.checked;box.onchange()}})()</script>"""
            if kind == "consoleata":
                body += """<script>const ext=document.querySelector("[name=extension]");
ext.oninput=()=>document.querySelector("[name=username]").value=ext.value;ext.oninput()</script>"""
            elif not console and not per_port:
                body += """<script>const box=document.querySelector('[name=auto]'), fields=document.querySelector('fieldset');
box.onchange=()=>fields.hidden=fields.disabled=!box.checked;box.onchange()</script>"""
        body += "<button>Save</button>" if key else "<button>Add</button>"
        if key and template and template.get("check_sync"):
            device = "ATA" if per_port else "phone"
            body += f'<button type="submit" name="reprovision" value="1" formnovalidate>Reprovision {device}</button>'
        if key and template:
            for action_id, device_action in template.get("device_actions", {}).items():
                body += (
                    f'<button type="submit" name="device_action" value="{h(action_id)}" formnovalidate>'
                    f'{h(device_action["label"])}</button>'
                )
    response = page(title, sip_form_frame(body + "</form>"), "endpoints", user)
    if not partition and hasattr(response, "headers"):
        response.headers["Cache-Control"] = "no-store"
    return response



def sip_simple_form(request, page, user, row=None, action=""):
    from srv.web.pages.messages.form_common import (
        MESSAGE_FORM_SCRIPT, MESSAGE_FORM_STYLE, message_variable_field_html, message_variable_guide_html,
    )
    from srv.web.pages.messages.recipients import recipient_groups

    if action == "delete":
        if request.method == "POST":
            sip_execute(f"DELETE FROM `{SIP_OUTPUT_TABLE}` WHERE id=%s AND mode=%s", (row["id"], SIP_OUTPUT_MODE_SIMPLE))
            return sip_endpoint_saved(request, page, user)
        body = f'<form method="post" class="grid surface"><p class="meta">Delete {h(row["name"] or row["number"])}?</p><button class="danger" type="submit">Delete Endpoint</button></form>'
        return page(SIP_SIMPLE_LABEL, sip_form_frame(body), "endpoints", user)

    trunks = {str(item["id"]): item for item in sip_trunk_output_choices()}
    destination = str(row["number"] if row else "")
    trunk_id = str(row["trunk_id"] if row else "")
    template = row["simple_template"] if row and row["simple_template"] is not None else "{longmessage}"
    markdown = bool(row and row.get("simple_markdown"))
    multiline = bool(row and row.get("simple_multiline"))
    audience = (row or {}).get("message_audience") or "internal"
    error = ""
    if request.method == "POST":
        destination = request.form.get("destination", "").strip()
        trunk_id = request.form.get("trunk_id", "")
        template = request.form.get("simple_template", "{longmessage}")
        markdown = request.form.get("simple_markdown") == "1"
        multiline = request.form.get("simple_multiline") == "1"
        audience = "public" if request.form.get("message_audience") == "public" else "internal"
        values = (destination, trunk_id, template, int(markdown), int(multiline), audience)
        if not destination or len(destination) > 255 or re.search(r"[\s<>\x00-\x1f\x7f]", destination):
            error = "Enter a valid destination."
        elif trunk_id not in trunks:
            error = "Choose a valid SIP trunk."
        elif row:
            sip_execute(
                f"UPDATE `{SIP_OUTPUT_TABLE}` SET number=%s, trunk_id=%s, simple_template=%s, "
                "simple_markdown=%s, simple_multiline=%s, message_audience=%s WHERE id=%s AND mode=%s",
                (*values, row["id"], SIP_OUTPUT_MODE_SIMPLE),
            )
            return sip_endpoint_saved(request, page, user)
        else:
            sip_execute(
                f"INSERT INTO `{SIP_OUTPUT_TABLE}` "
                "(number, trunk_id, simple_template, simple_markdown, simple_multiline, message_audience, mode) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (*values, SIP_OUTPUT_MODE_SIMPLE),
            )
            return sip_endpoint_saved(request, page, user)
    trunk_options = '<option value="">Choose a SIP trunk</option>' + "".join(
        f'<option value="{h(key)}"{" selected" if key == trunk_id else ""}>{h(siptrunks_row_name(item))}</option>'
        for key, item in trunks.items()
    )
    template_field = message_variable_field_html(
        "simple_template", "Template",
        f'<textarea class="control" id="simple_template" name="simple_template" rows="5">{h(template)}</textarea>',
    )
    choices = "".join(
        f'<button type="button" class="message-variable-choice" onclick="insertVariableSnippet(\'{{{key}}}\')">{label}</button>'
        for key, label in SIP_SIMPLE_FIELDS.items()
    )
    body = f"""
<style>{MESSAGE_FORM_STYLE}</style>
{f'<div class="error">{h(error)}</div>' if error else ''}
<form method="post" class="grid surface">
<div class="row"><label for="destination">Destination</label><input class="control" id="destination" name="destination" value="{h(destination)}" maxlength="255" required></div>
<div class="row"><label for="trunk_id">SIP Trunk</label><select class="control" id="trunk_id" name="trunk_id" required>{trunk_options}</select></div>
{template_field}
<div class="row"><label for="simple_markdown">Markdown mode</label>
<select class="control" id="simple_markdown" name="simple_markdown">
<option value="0">Strip markdown (text/plain)</option>
<option value="1"{" selected" if markdown else ""}>Send markdown data (text/markdown)</option>
</select></div>
<div class="row"><label for="simple_multiline">Line breaks</label>
<select class="control" id="simple_multiline" name="simple_multiline">
<option value="0">Consolidate into one line</option>
<option value="1"{" selected" if multiline else ""}>Send as multiple lines</option>
</select></div>
<div class="row"><label for="simple_message_audience">Message Audience</label>
<select class="control" id="simple_message_audience" name="message_audience">
<option value="internal">Internal (Main)</option>
<option value="public"{" selected" if audience == "public" else ""}>Public</option>
</select></div>
<button type="submit">{'Save' if row else 'Add'}</button>
</form>
{message_variable_guide_html(choices, recipient_groups=recipient_groups(user))}
<script>{MESSAGE_FORM_SCRIPT}</script>"""
    return page(SIP_SIMPLE_LABEL, sip_form_frame(body), "endpoints", user)


class BuiltinSipTrunksWeb:
    freepbx_destination = False
    vendor_module = "siptrunks"
    def forms(self):
        return {
            "ip": {
                "label": "Basic SIP Trunk (IP)",
                "description": "IP-based authentication. No username/passwords. No registration. SIP/RTP ports must be reachable from Open Paging Server to the VoIP server and vise versa.",
            },
            "auth": {
                "label": "Inbound-Authenticated SIP Trunk",
                "description": "Trunk a VoIP server into Open Paging Server. Most flexible and recommended if using a IP-PBX. Requires the SIP/RTP ports of Open Paging Server to be reachable from the VoIP server.",
            },
            "outbound": {
                "label": "Outbound-Authenticated SIP Trunk",
                "description": "Trunk Open Paging Server into a VoIP server or ITSP. Does not require SIP/RTP to be open to the internet on this server.",
            },
            "number": {"label": "Outbound Dial", "description": "Send broadcasts to any phone number or extension over a SIP trunk. Such as cellphones, POTS telephones, zone controllers, page groups, and more. Use outbound dial endpoints in any group."},
            "simple": {"label": SIP_SIMPLE_LABEL, "description": "Send outbound instant messages to supported devices for visual broadcasts"},
        }

    def render_message_vendor_specific(self, value="", field_name="", context=None):
        if context and context.get("module") != self.vendor_module:
            return ""
        capabilities = sip_message_override_capabilities(self.freepbx_destination)
        if not capabilities["cid"] and not capabilities["cnam"]:
            return ""
        current = sip_parse_json_object(value)
        html_parts = []
        if capabilities["cnam"]:
            html_parts.append(
                f'<div class="row"><label>CNAM Caller ID Name</label><input class="control" name="{h(field_name)}__cnam_name" value="{h(current.get("cnam_name") or "")}"></div>'
            )
        if capabilities["cid"]:
            html_parts.append(
                f'<div class="row"><label>CID Number</label><input class="control" name="{h(field_name)}__cid_number" value="{h(current.get("cid_number") or "")}"></div>'
            )
        if not html_parts:
            return ""
        title = "FreePBX" if self.freepbx_destination else "SIP Trunks"
        return {"title": title, "html": '<div class="grid">' + "".join(html_parts) + "</div>"}

    def render_form(self, form_type, request, conn_factory, page, user):
        if request.method == "GET" and request.args.get("sip_saved") == "1":
            return sip_endpoint_saved(request, page, user)
        if request.method == "POST":
            with sip_endpoint_write_lock() as acquired:
                if not acquired:
                    return page("Endpoint Busy", "<p>Another SIP endpoint is being saved. Go back and try again.</p>", "endpoints", user, status=503)
                return self._render_form(form_type, request, conn_factory, page, user)
        return self._render_form(form_type, request, conn_factory, page, user)

    def _render_form(self, form_type, request, conn_factory, page, user):
        ensure_siptrunks_schema()
        if form_type not in self.forms():
            return page("Endpoint Form", "Unknown endpoint type.", "endpoints", user, status=404)
        if form_type == "simple":
            return sip_simple_form(request, page, user)
        if form_type == "route":
            return outbound_route_form("", "", request, page, user)
        if form_type.startswith("prov_"):
            template = provisioning.templates().get(form_type)
            if not template:
                return page("Endpoint Form", "Provisioning module unavailable.", "endpoints", user, status=409)
            return manage_sip_device(template["kind"], "", "", request, page, user, form_type)
        if form_type in {"partition", "generic", "phone", "consoleata","ata"}:
            return manage_sip_device("speaker" if form_type=="generic" else form_type, "", "", request, page, user)
        if form_type == "transparent":
            from srv.web.pages.sip_transparent import render_profile
            return render_profile(request, page, user)
        error = ""
        values = {
            "ip": {"name": "", "ipaddr": ""},
            "auth": {"name": "", "username": "", "password": "", "ipaddr": "0.0.0.0"},
            "outbound": sip_outbound_trunk_form_values(),
            "dialplan": {"name": "", "extension": "", "group": "", "trigger_type": "page", "message_id": "", "wakeup_trunk_id": "",
                         "paging_mode": "live", "asset_name": "",
                         "play_stream_kind": "network", "play_stream_source": "",
                         "require_passcode": "", "passcode": "", "disa_supervision": "", "disa_frequency": "2600"},
            "number": sip_number_form_values(),
        }[form_type]
        if form_type in {"ip", "auth", "outbound"} and request.method == "POST":
            trunk_user = request.form.get("username", "").strip()
            if trunk_user.lower().startswith(("ipspk", "ata-")) or (trunk_user and sip_query_all(
                    "SELECT id FROM `sip-trunks` WHERE speaker_delay IS NOT NULL AND username=%s", (trunk_user,))):
                return page("SIP Trunks", "This username is reserved for a SIP device.", "endpoints", user, status=400)
            try:
                access = sip_access(request.form)
                direct = int(bool(request.form.get("direct_media")))
            except ValueError as exc:
                return page("SIP Trunks", h(exc), "endpoints", user, status=400)
        if request.method == "POST":
            if form_type == "ip":
                values["name"] = request.form.get("name", "").strip()
                values["ipaddr"] = request.form.get("ipaddr", "").strip()
                if not values["name"] or not values["ipaddr"]:
                    error = "Name and IP address are required."
                elif not sip_valid_ip(values["ipaddr"]):
                    error = "Enter a valid IP address."
                elif sip_query_all(f"SELECT id FROM `{SIP_TRUNK_TABLE}` WHERE auth='IP' AND ipaddr=%s", (values["ipaddr"],)):
                    error = "That SIP trunk IP already exists."
                else:
                    sip_execute(
                        f"INSERT INTO `{SIP_TRUNK_TABLE}` (direct_media, partition_ids, name, auth, trunk_type, username, password, ipaddr, status) VALUES (%s,%s,%s,'IP',%s,NULL,NULL,%s,'Offline')",
                        (direct, access, values["name"], SIP_TRUNK_TYPE_IP, values["ipaddr"]),
                    )
                    return sip_endpoint_saved(request, page, user)
            elif form_type == "auth":
                for key in values:
                    values[key] = request.form.get(key, values[key]).strip()
                if not values["name"] or not values["username"] or not values["password"]:
                    error = "Name, username, and password are required."
                elif not sip_valid_ip_or_network(values["ipaddr"] or "0.0.0.0"):
                    error = "Enter a valid IP restriction."
                elif sip_query_all(f"SELECT id FROM `{SIP_TRUNK_TABLE}` WHERE auth='USERPASS' AND username=%s", (values["username"],)):
                    error = "That SIP trunk username already exists."
                else:
                    sip_execute(
                        f"INSERT INTO `{SIP_TRUNK_TABLE}` (direct_media, partition_ids, name, auth, trunk_type, username, password, ipaddr, status) VALUES (%s,%s,%s,'USERPASS',%s,%s,%s,%s,'Offline')",
                        (direct, access, values["name"], SIP_TRUNK_TYPE_INBOUND_AUTH, values["username"], values["password"], values["ipaddr"] or "0.0.0.0"),
                    )
                    return sip_registration_confirmation(
                        request, page, user, self.forms()[form_type]["label"], values["name"],
                        values["username"], values["password"], form_type,
                    )
            elif form_type == "outbound":
                values = sip_outbound_trunk_form_values()
                values["name"] = request.form.get("name", "").strip()
                values["username"] = request.form.get("username", "").strip()
                values["password"] = request.form.get("password", "").strip()
                values["callerid_number"] = request.form.get("callerid_number", "").strip()
                values["callerid_name"] = request.form.get("callerid_name", "").strip()
                values["outbound_nat"] = sip_clean_outbound_nat(request.form.get("outbound_nat", "auto"))
                values["servers"] = sip_outbound_server_values_from_form(request.form)
                try:
                    collected_servers = sip_collect_outbound_servers(request.form)
                except ValueError as exc:
                    error = str(exc)
                if not error and (not values["name"] or not values["username"] or not values["password"]):
                    error = "Name, username, and password are required."
                elif not error and sip_query_all(
                    f"SELECT id FROM `{SIP_TRUNK_TABLE}` WHERE trunk_type=%s AND username=%s",
                    (SIP_TRUNK_TYPE_OUTBOUND_AUTH, values["username"]),
                ):
                    error = "That outbound SIP trunk username already exists."
                if not error:
                    values["servers"] = collected_servers
                    sip_execute(
                        f"INSERT INTO `{SIP_TRUNK_TABLE}` "
                        f"(direct_media, partition_ids, name, auth, trunk_type, username, password, ipaddr, status, callerid_number, callerid_name, servers_json, outbound_nat, connected_server, connected_transport) "
                        f"VALUES (%s,%s,%s,'OUTBOUND',%s,%s,%s,'0.0.0.0','Offline',%s,%s,%s,%s,'','')",
                        (direct, access,
                            values["name"],
                            SIP_TRUNK_TYPE_OUTBOUND_AUTH,
                            values["username"],
                            values["password"],
                            values["callerid_number"],
                            values["callerid_name"],
                            json.dumps(values["servers"], separators=(",", ":")),
                            values["outbound_nat"],
                        ),
                    )
                    return sip_endpoint_saved(request, page, user)
            elif form_type == "number":
                values = sip_number_form_values()
                values["name"] = request.form.get("name", "").strip()
                values["trunk_id"] = str(freepbx.DESTINATION_TRUNK_ID) if self.freepbx_destination else request.form.get("trunk_id", "").strip()
                values["number"] = request.form.get("number", "").strip()
                values["cid_number"] = request.form.get("cid_number", "").strip()
                values["cnam_name"] = request.form.get("cnam_name", "").strip()
                values["allow_cid_override"] = "1" if request.form.get("allow_cid_override") else ""
                values["allow_cnam_override"] = "1" if request.form.get("allow_cnam_override") else ""
                values["mode"] = sip_clean_output_mode(request.form.get("mode"))
                values["message_audience"] = "public" if request.form.get("message_audience") == "public" else "internal"
                values["amd_enabled"] = "1" if request.form.get("amd_enabled") else ""
                values["amd_action"] = str(request.form.get("amd_action") or "hangup").strip().lower()
                values["amd_retry_limit"] = str(sip_clean_retry_limit(request.form.get("amd_retry_limit")))
                values["amd_retry_delay"] = str(sip_clean_retry_delay(request.form.get("amd_retry_delay")))
                values["answer_delay"] = str(sip_clean_playback_delay(request.form.get("answer_delay", values["answer_delay"]), 1))
                values["announcement_delay"] = str(sip_clean_playback_delay(request.form.get("announcement_delay", values["announcement_delay"]), 3))
                values["answer_timeout"] = str(sip_clean_answer_timeout(request.form.get("answer_timeout")))
                values["answer_timeout_retry_limit"] = str(sip_clean_retry_limit(request.form.get("answer_timeout_retry_limit")))
                values["answer_timeout_retry_delay"] = str(sip_clean_retry_delay(request.form.get("answer_timeout_retry_delay")))
                values["alert_info_mode"] = sip_clean_alert_info_mode(request.form.get("alert_info_mode"))
                values["alert_info_value"] = request.form.get("alert_info_value", "").strip()
                values["headers"] = sip_collect_header_rows(request.form) or [{"name": "", "value": ""}]
                if not values["name"] or not values["number"]:
                    error = "Name and number are required."
                elif (destination_error := self.number_destination_error(values)):
                    error = destination_error
                elif sip_output_destination_exists(values["trunk_id"], values["number"], values["mode"]):
                    error = "An outbound dial endpoint already exists for that number, trunk, and mode."
                elif values["amd_action"] not in SIP_OUTPUT_AMD_ACTIONS:
                    error = "Choose a valid answering machine action."
                elif values["alert_info_mode"] == "custom" and not values["alert_info_value"]:
                    error = "Enter a custom Alert-Info value."
                if not error:
                    try:
                        sip_collect_number_prompts(request, values, user)
                    except ValueError as exc:
                        error = str(exc)
                if not error:
                    alert_value = values["alert_info_value"] if values["alert_info_mode"] == "custom" else SIP_ALERT_INFO_PRESETS.get(values["alert_info_mode"], "")
                    sip_execute(
                        f"INSERT INTO `{SIP_OUTPUT_TABLE}` "
                        f"(`name`, `trunk_id`, `number`, `cid_number`, `cnam_name`, `allow_cid_override`, `allow_cnam_override`, `mode`, `amd_enabled`, `amd_action`, `amd_retry_limit`, `message_audience`, `announcement_prompt`, `announcement_prompt_high`, `announcement_prompt_emergency`, `replay_prompt`, `announcement_delay`, `answer_delay`, `amd_retry_delay`, `answer_timeout`, `answer_timeout_retry_limit`, `answer_timeout_retry_delay`, `alert_info_mode`, `alert_info_value`, `headers_json`) "
                        f"VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (
                            values["name"],
                            values["trunk_id"],
                            values["number"],
                            values["cid_number"],
                            values["cnam_name"],
                            1 if values["allow_cid_override"] == "1" else 0,
                            1 if values["allow_cnam_override"] == "1" else 0,
                            values["mode"],
                            1 if values["amd_enabled"] == "1" else 0,
                            values["amd_action"],
                            values["amd_retry_limit"],
                            values["message_audience"],
                            values["announcement_prompt"],
                            values["announcement_prompt_high"],
                            values["announcement_prompt_emergency"],
                            values["replay_prompt"],
                            values["announcement_delay"],
                            values["answer_delay"],
                            values["amd_retry_delay"],
                            values["answer_timeout"],
                            values["answer_timeout_retry_limit"],
                            values["answer_timeout_retry_delay"],
                            values["alert_info_mode"],
                            alert_value,
                            json.dumps(sip_clean_headers(values["headers"]), separators=(",", ":")),
                        ),
                    )
                    return sip_endpoint_saved(request, page, user)
            else:
                for key in values:
                    values[key] = request.form.get(key, values[key]).strip()
                values["require_passcode"] = "1" if request.form.get("require_passcode") else ""
                values["group"] = sip_clean_groups(values["group"] or request.form.getlist("group_item"))
                values["passcode"] = values["passcode"].upper() if values["require_passcode"] == "1" else ""
                values["disa_supervision"] = bool(request.form.get("disa_supervision"))
                values["disa_outbound"] = request.form.get("disa_outbound") == "1"
                values["play_stream_source"] = request.form.get(
                    "play_stream_linein" if values["play_stream_kind"] == "linein" else "play_stream_source", ""
                ).strip()
                disa_frequency = values["disa_frequency"] if values["disa_supervision"] else ""
                try:
                    partition, priority = route_values(request.form)
                    if values["trigger_type"] == "intercom":
                        values["message_id"] = intercom_value(request.form)
                    elif values["trigger_type"] == "manualbell":
                        values["message_id"] = manual_bell_value(request.form,user)
                    trigger = sip_dialplan_trigger(
                        values["trigger_type"], values["message_id"], values["wakeup_trunk_id"], disa_frequency,
                        values["play_stream_kind"], values["play_stream_source"],
                        disa_outbound=values["disa_outbound"],
                        paging_mode=values["paging_mode"],
                        asset_name=values["asset_name"], user=user,
                    )
                except ValueError as exc:
                    trigger = ""
                    error = str(exc)
                if values["trigger_type"] not in {"page", "message", "panic"}:
                    values["group"] = ""
                if values["trigger_type"] == "panic":
                    values["passcode"] = ""
                if error:
                    pass
                elif not values["name"] or not values["extension"]:
                    error = "Name and extension are required."
                elif not re.fullmatch(r"[0-9*#]+", values["extension"]):
                    error = "Extension can only contain 0-9, *, and #."
                elif values["trigger_type"] not in {"page", "message", "panic", "playasset", "playstream", "#testtone", "#echotest", "wakeup", "disa", "intercom", "manualbell"}:
                    error = "Choose a valid trigger."
                elif values["trigger_type"] == "disa" and values["disa_supervision"] and disa_frequency not in {"2600", "2400"}:
                    error = "Choose a valid DISA supervision frequency."
                elif values["trigger_type"] == "wakeup" and not wakeup.enabled(get_db_connection):
                    error = "Wake Up Calls is disabled."
                elif (values["trigger_type"] == "wakeup" and values["wakeup_trunk_id"] not in {"", wakeup.ORIGIN_TRUNK}
                      and values["wakeup_trunk_id"] not in wakeup_routes()):
                    error = "Choose a callback partition or direct trunk."
                elif values["trigger_type"] == "message" and not values["message_id"]:
                    error = "Choose a message."
                elif values["trigger_type"] in {"page", "message", "panic"} and not values["group"]:
                    error = "Choose at least one group."
                elif values["passcode"] and not re.fullmatch(r"[0-9A-D]+", values["passcode"]):
                    error = "Passcode can only contain 0-9 and A-D."
                elif route_exists(values["extension"], partition, priority):
                    error = "That extension and priority already exist in this partition."
                else:
                    write_route(partition, priority, values["name"], values["extension"], values["group"], trigger, values["passcode"])
                    return sip_endpoint_saved(request, page, user)
        if form_type == "ip":
            body = f"""<form method="post" class="grid surface">
<div class="row"><label>Name</label><input class="control" name="name" value="{h(values["name"])}" required></div>
<div class="row"><label>IP Address</label><input class="control" name="ipaddr" value="{h(values["ipaddr"])}" required></div>
<button type="submit">Add Basic SIP Trunk (IP)</button></form>"""
        elif form_type == "auth":
            from srv.web import password_field
            secret = values["password"] or password_field.create_generated_password()
            body = f"""<form method="post" class="grid surface">
<div class="row"><label>Name</label><input class="control" name="name" value="{h(values["name"])}" required></div>
<div class="row"><label>Username</label><input class="control" name="username" value="{h(values["username"])}" required></div>
<div class="row"><label for="password">Password</label>{password_field.standalone(secret)}</div>
<div class="row"><label>IP Restriction</label><input class="control" name="ipaddr" value="{h(values["ipaddr"])}" required></div>
<button type="submit">Add Inbound-Authenticated SIP Trunk</button></form>"""
        elif form_type == "outbound":
            body = sip_outbound_trunk_form_html(values, error, "Add Outbound-Authenticated SIP Trunk")
        elif form_type == "number":
            label = "Add FreePBX Destination" if self.freepbx_destination else "Add SIP Number Endpoint"
            body = sip_number_form_html(values, error, label, freepbx_destination=self.freepbx_destination)
        else:
            body = extension_form(values, request, "Add Extension", user)
        if error and form_type in {"ip", "auth", "dialplan"}:
            body = f'<div class="error">{h(error)}</div>' + body
        if form_type in {"ip", "auth", "outbound"}:
            body = insert_access_fields(body, request.form if request.method == "POST" else {})
        response = page(self.forms()[form_type]["label"], sip_form_frame(body), "endpoints", user)
        if form_type == "auth" and hasattr(response, "headers"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def number_destination_error(self, values):
        if self.freepbx_destination:
            if not freepbx.DESTINATION_NUMBER.fullmatch(values["number"]):
                return "Enter a FreePBX extension or phone number."
        elif values["trunk_id"] not in {str(item.get("id")) for item in sip_trunk_output_choices()}:
            return "Choose a valid SIP trunk."
        return ""

    def render_action(self, action, endpoint_id, request, conn_factory, page, user):
        if request.method == "GET" and request.args.get("sip_saved") == "1":
            return sip_endpoint_saved(request, page, user)
        if request.method == "POST":
            with sip_endpoint_write_lock() as acquired:
                if not acquired:
                    return page("Endpoint Busy", "<p>Another SIP endpoint is being saved. Go back and try again.</p>", "endpoints", user, status=503)
                return self._render_action(action, endpoint_id, request, conn_factory, page, user)
        return self._render_action(action, endpoint_id, request, conn_factory, page, user)

    def _render_action(self, action, endpoint_id, request, conn_factory, page, user):
        ensure_siptrunks_schema()
        kind, _, row_id = str(endpoint_id or "").partition("-")
        if kind == "speaker" and row_id.isdigit():
            devices = sip_query_all("SELECT device_kind FROM `sip-trunks` WHERE id=%s AND speaker_delay IS NOT NULL", (row_id,))
            kind = devices[0]["device_kind"] if devices else "invalid"
        form_kind = {"speaker": "generic", "trunk": "ip"}.get(kind, kind)
        if form_kind not in self.forms():
            return page("Endpoint Action", "Invalid endpoint type.", "endpoints", user, status=400)
        if kind == "route" and row_id.isdigit() and action in {"edit","delete"}:
            return outbound_route_form(row_id, action, request, page, user)
        if kind in {"partition", *DEVICE_MODULE} and row_id.isdigit() and action in {"edit", "delete"}:
            return manage_sip_device(kind, row_id, action, request, page, user)
        if kind == "transparent" and row_id.isdigit() and action in {"edit", "delete"}:
            from srv.web.pages.sip_transparent import render_profile
            return render_profile(request, page, user, row_id, action)
        if action not in {"edit", "delete"} or kind not in {"trunk", "dialplan", "number", "simple"} or not row_id.isdigit():
            return page("Endpoint Action", "<h1>Invalid endpoint action</h1>", "endpoints", user, status=400)
        table = SIP_TRUNK_TABLE if kind == "trunk" else SIP_DIALPLAN_TABLE if kind == "dialplan" else SIP_OUTPUT_TABLE
        rows = sip_query_all(f"SELECT * FROM `{table}` WHERE id=%s LIMIT 1", (row_id,))
        if not rows:
            return page("Endpoint Action", "<h1>Endpoint not found</h1>", "endpoints", user, status=404)
        row = rows[0]
        if kind == "dialplan" and str(row.get("trigger") or "").startswith("nightringer:"):
            return page("Endpoint Action", "Endpoint not found.", "endpoints", user, status=404)
        if table == SIP_OUTPUT_TABLE and (row.get("mode") == SIP_OUTPUT_MODE_SIMPLE) != (kind == "simple"):
            return page("Endpoint Action", "<h1>Endpoint not found</h1>", "endpoints", user, status=404)
        if table == SIP_OUTPUT_TABLE and (row["trunk_id"] == freepbx.DESTINATION_TRUNK_ID) != self.freepbx_destination:
            return page("Endpoint Action", "<h1>Endpoint not found</h1>", "endpoints", user, status=404)
        if kind == "simple":
            return sip_simple_form(request, page, user, row, action)
        if kind == "dialplan" and row.get("parent_id") and sip_query_all(
                f"SELECT id FROM `{SIP_DIALPLAN_TABLE}` WHERE id=%s AND speaker_id IS NOT NULL AND extension<>%s",
                (row["parent_id"], row["extension"])):
            return page("Alternate Extension", "Manage this alternate extension under SIP Consoles.", "endpoints", user, status=400)
        if kind == "dialplan" and row.get("speaker_id"):
            devices = sip_query_all("SELECT device_kind,prov_template,prov_parent FROM `sip-trunks` WHERE id=%s",
                                    (row["speaker_id"],))
            if devices:
                device = devices[0]
                if device["device_kind"] in {"phone", "consoleata"}:
                    return page("Console Extension", "Manage this extension under SIP Consoles.", "endpoints", user, status=400)
                if device["device_kind"] == "ata" and (device["prov_template"] or device["prov_parent"]):
                    return page("ATA Extension", "Manage this extension under SIP ATAs.", "endpoints", user, status=400)
        if row.get("parent_id") or (kind == "trunk" and row.get("speaker_delay") is not None):
            return page("Endpoint", "Invalid trunk.", "endpoints", user, status=404)
        error = ""
        if kind == "trunk" and action == "edit" and request.method == "POST":
            trunk_user = request.form.get("username", "").strip()
            if trunk_user.lower().startswith(("ipspk", "ata-")) or (trunk_user and sip_query_all(
                    "SELECT id FROM `sip-trunks` WHERE speaker_delay IS NOT NULL AND username=%s", (trunk_user,))):
                return page("SIP Trunks", "This username is reserved for a SIP device.", "endpoints", user, status=400)
            try:
                access = sip_access(request.form)
                direct = int(bool(request.form.get("direct_media")))
            except ValueError as exc:
                return page("SIP Trunks", h(exc), "endpoints", user, status=400)
        if request.method == "POST":
            if action == "delete":
                if kind == "trunk":
                    profiles = sip_query_all(f"SELECT inbound_trunk, rules FROM `{transparent.PROFILE_TABLE}`")
                    if any(
                        str(profile["inbound_trunk"]) == row_id or any(
                            str(rule.get("outbound_trunk")) == row_id for rule in transparent.decode_rules(profile["rules"])
                        ) for profile in profiles
                    ):
                        error = "Remove this trunk from transparent profiles before deleting it."
                    elif sip_query_all("SELECT id FROM sip_outbound_routes WHERE trunk_id=%s", (row_id,)):
                        error = "Remove this trunk from outbound routes first."
                    elif sip_query_all(f"SELECT id FROM `{SIP_OUTPUT_TABLE}` WHERE trunk_id=%s LIMIT 1", (row_id,)):
                        error = "Delete SIP output endpoints that use this trunk first."
                    else:
                        sip_execute(f"DELETE FROM `{table}` WHERE id=%s", (row_id,))
                        return sip_endpoint_saved(request, page, user)
                else:
                    if kind == "dialplan":
                        execute_dialplan_change(f"DELETE FROM `{table}` WHERE id=%s OR parent_id=%s", (row_id, row_id))
                    else:
                        sip_execute(f"DELETE FROM `{table}` WHERE id=%s", (row_id,))
                    return sip_endpoint_saved(request, page, user)
            elif kind == "trunk":
                auth_type = str(row.get("auth") or "IP").upper()
                if auth_type == "IP":
                    name = request.form.get("name", "").strip()
                    ipaddr = request.form.get("ipaddr", "").strip()
                    holdbehavior = request.form.get("holdbehavior", "passrtp").strip().lower()
                    if not name:
                        error = "Name is required."
                    elif holdbehavior not in {"passrtp", "pausertp", "endcall"}:
                        error = "Choose a valid hold behavior."
                    elif not ipaddr or not sip_valid_ip(ipaddr):
                        error = "Enter a valid IP address."
                    elif ipaddr != row["ipaddr"] and sip_query_all(
                        f"SELECT id FROM `{table}` WHERE auth='IP' AND ipaddr=%s AND id<>%s", (ipaddr, row_id),
                    ):
                        error = "That SIP trunk IP already exists."
                    else:
                        sip_execute(
                            f"UPDATE `{table}` SET direct_media=%s, partition_ids=%s, name=%s, trunk_type=%s, username=NULL, password=NULL, ipaddr=%s, holdbehavior=%s WHERE id=%s",
                            (direct, access, name, SIP_TRUNK_TYPE_IP, ipaddr, holdbehavior, row_id),
                        )
                        return sip_endpoint_saved(request, page, user)
                    row.update({"name": name, "ipaddr": ipaddr, "holdbehavior": holdbehavior, "trunk_type": SIP_TRUNK_TYPE_IP})
                elif siptrunks_is_outbound_row(row):
                    values = sip_outbound_trunk_form_values(row)
                    values["name"] = request.form.get("name", "").strip()
                    values["username"] = request.form.get("username", "").strip()
                    values["password"] = request.form.get("password", "").strip()
                    values["callerid_number"] = request.form.get("callerid_number", "").strip()
                    values["callerid_name"] = request.form.get("callerid_name", "").strip()
                    values["outbound_nat"] = sip_clean_outbound_nat(request.form.get("outbound_nat", "auto"))
                    values["servers"] = sip_outbound_server_values_from_form(request.form)
                    try:
                        collected_servers = sip_collect_outbound_servers(request.form)
                    except ValueError as exc:
                        error = str(exc)
                    if not error and (not values["name"] or not values["username"] or not values["password"]):
                        error = "Name, username, and password are required."
                    elif not error and sip_query_all(
                        f"SELECT id FROM `{SIP_TRUNK_TABLE}` WHERE trunk_type=%s AND username=%s AND id<>%s",
                        (SIP_TRUNK_TYPE_OUTBOUND_AUTH, values["username"], row_id),
                    ):
                        error = "That outbound SIP trunk username already exists."
                    if not error:
                        values["servers"] = collected_servers
                        sip_execute(
                            f"UPDATE `{table}` SET direct_media=%s, partition_ids=%s, name=%s, auth='OUTBOUND', trunk_type=%s, username=%s, password=%s, callerid_number=%s, callerid_name=%s, servers_json=%s, outbound_nat=%s WHERE id=%s",
                            (direct, access,
                                values["name"],
                                SIP_TRUNK_TYPE_OUTBOUND_AUTH,
                                values["username"],
                                values["password"],
                                values["callerid_number"],
                                values["callerid_name"],
                                json.dumps(values["servers"], separators=(",", ":")),
                                values["outbound_nat"],
                                row_id,
                            ),
                        )
                        return sip_endpoint_saved(request, page, user)
                    row.update(values)
                else:
                    name = request.form.get("name", "").strip()
                    username = request.form.get("username", "").strip()
                    password = request.form.get("password", "").strip()
                    ipaddr = request.form.get("ipaddr", "").strip()
                    holdbehavior = request.form.get("holdbehavior", "passrtp").strip().lower()
                    if not name:
                        error = "Name is required."
                    elif holdbehavior not in {"passrtp", "pausertp", "endcall"}:
                        error = "Choose a valid hold behavior."
                    elif not username or not password:
                        error = "Username and password are required."
                    elif not sip_valid_ip_or_network(ipaddr or "0.0.0.0"):
                        error = "Enter a valid IP restriction."
                    elif username != row["username"] and sip_query_all(
                        f"SELECT id FROM `{table}` WHERE auth='USERPASS' AND username=%s AND id<>%s", (username, row_id),
                    ):
                        error = "That SIP trunk username already exists."
                    else:
                        sip_execute(
                            f"UPDATE `{table}` SET direct_media=%s, partition_ids=%s, name=%s, trunk_type=%s, username=%s, password=%s, ipaddr=%s, holdbehavior=%s WHERE id=%s",
                            (direct, access, name, SIP_TRUNK_TYPE_INBOUND_AUTH, username, password, ipaddr or "0.0.0.0", holdbehavior, row_id),
                        )
                        return sip_endpoint_saved(request, page, user)
                    row.update({"name": name, "username": username, "password": password, "ipaddr": ipaddr, "holdbehavior": holdbehavior, "trunk_type": SIP_TRUNK_TYPE_INBOUND_AUTH})
            elif kind == "number":
                values = sip_number_form_values(row)
                values["name"] = request.form.get("name", "").strip()
                values["trunk_id"] = str(freepbx.DESTINATION_TRUNK_ID) if self.freepbx_destination else request.form.get("trunk_id", "").strip()
                values["number"] = request.form.get("number", "").strip()
                values["cid_number"] = request.form.get("cid_number", "").strip()
                values["cnam_name"] = request.form.get("cnam_name", "").strip()
                values["allow_cid_override"] = "1" if request.form.get("allow_cid_override") else ""
                values["allow_cnam_override"] = "1" if request.form.get("allow_cnam_override") else ""
                values["mode"] = sip_clean_output_mode(request.form.get("mode"))
                values["message_audience"] = "public" if request.form.get("message_audience") == "public" else "internal"
                values["amd_enabled"] = "1" if request.form.get("amd_enabled") else ""
                values["amd_action"] = str(request.form.get("amd_action") or "hangup").strip().lower()
                values["amd_retry_limit"] = str(sip_clean_retry_limit(request.form.get("amd_retry_limit")))
                values["amd_retry_delay"] = str(sip_clean_retry_delay(request.form.get("amd_retry_delay")))
                values["answer_delay"] = str(sip_clean_playback_delay(request.form.get("answer_delay", values["answer_delay"]), 1))
                values["announcement_delay"] = str(sip_clean_playback_delay(request.form.get("announcement_delay", values["announcement_delay"]), 3))
                values["answer_timeout"] = str(sip_clean_answer_timeout(request.form.get("answer_timeout")))
                values["answer_timeout_retry_limit"] = str(sip_clean_retry_limit(request.form.get("answer_timeout_retry_limit")))
                values["answer_timeout_retry_delay"] = str(sip_clean_retry_delay(request.form.get("answer_timeout_retry_delay")))
                values["alert_info_mode"] = sip_clean_alert_info_mode(request.form.get("alert_info_mode"))
                values["alert_info_value"] = request.form.get("alert_info_value", "").strip()
                values["headers"] = sip_collect_header_rows(request.form) or [{"name": "", "value": ""}]
                if not values["name"] or not values["number"]:
                    error = "Name and number are required."
                elif (destination_error := self.number_destination_error(values)):
                    error = destination_error
                elif (
                    (values["trunk_id"], values["number"], values["mode"])
                    != (str(row["trunk_id"]), str(row["number"]), sip_clean_output_mode(row.get("mode")))
                    and sip_output_destination_exists(values["trunk_id"], values["number"], values["mode"], row_id)
                ):
                    error = "An outbound dial endpoint already exists for that number, trunk, and mode."
                elif values["amd_action"] not in SIP_OUTPUT_AMD_ACTIONS:
                    error = "Choose a valid answering machine action."
                elif values["alert_info_mode"] == "custom" and not values["alert_info_value"]:
                    error = "Enter a custom Alert-Info value."
                if not error:
                    try:
                        sip_collect_number_prompts(request, values, user)
                    except ValueError as exc:
                        error = str(exc)
                if not error:
                    alert_value = values["alert_info_value"] if values["alert_info_mode"] == "custom" else SIP_ALERT_INFO_PRESETS.get(values["alert_info_mode"], "")
                    sip_execute(
                        f"UPDATE `{table}` SET `name`=%s, `trunk_id`=%s, `number`=%s, `cid_number`=%s, `cnam_name`=%s, `allow_cid_override`=%s, `allow_cnam_override`=%s, `mode`=%s, `amd_enabled`=%s, `amd_action`=%s, `amd_retry_limit`=%s, `message_audience`=%s, `announcement_prompt`=%s, `announcement_prompt_high`=%s, `announcement_prompt_emergency`=%s, `replay_prompt`=%s, `announcement_delay`=%s, `answer_delay`=%s, `amd_retry_delay`=%s, `answer_timeout`=%s, `answer_timeout_retry_limit`=%s, `answer_timeout_retry_delay`=%s, `alert_info_mode`=%s, `alert_info_value`=%s, `headers_json`=%s WHERE id=%s",
                        (
                            values["name"],
                            values["trunk_id"],
                            values["number"],
                            values["cid_number"],
                            values["cnam_name"],
                            1 if values["allow_cid_override"] == "1" else 0,
                            1 if values["allow_cnam_override"] == "1" else 0,
                            values["mode"],
                            1 if values["amd_enabled"] == "1" else 0,
                            values["amd_action"],
                            values["amd_retry_limit"],
                            values["message_audience"],
                            values["announcement_prompt"],
                            values["announcement_prompt_high"],
                            values["announcement_prompt_emergency"],
                            values["replay_prompt"],
                            values["announcement_delay"],
                            values["answer_delay"],
                            values["amd_retry_delay"],
                            values["answer_timeout"],
                            values["answer_timeout_retry_limit"],
                            values["answer_timeout_retry_delay"],
                            values["alert_info_mode"],
                            alert_value,
                            json.dumps(sip_clean_headers(values["headers"]), separators=(",", ":")),
                            row_id,
                        ),
                    )
                    return sip_endpoint_saved(request, page, user)
                row.update(values)
            else:
                name = request.form.get("name", "").strip()
                extension = request.form.get("extension", "").strip()
                trigger_type = request.form.get("trigger_type", "page").strip()
                paging_mode = request.form.get("paging_mode", "live").strip()
                asset_name = request.form.get("asset_name", "").strip()
                message_id = request.form.get("message_id", "").strip()
                group = sip_clean_groups(request.form.get("group", "") or request.form.getlist("group_item"))
                passcode = request.form.get("passcode", "").strip().upper() if request.form.get("require_passcode") else ""
                wakeup_trunk_id = request.form.get("wakeup_trunk_id", "").strip()
                disa_supervision = bool(request.form.get("disa_supervision"))
                disa_outbound = request.form.get("disa_outbound") == "1"
                disa_frequency = request.form.get("disa_frequency", "2600").strip() if disa_supervision else ""
                play_stream_kind = request.form.get("play_stream_kind", "network").strip()
                play_stream_source = request.form.get(
                    "play_stream_linein" if play_stream_kind == "linein" else "play_stream_source", ""
                ).strip()
                try:
                    partition, priority = route_values(request.form)
                    if trigger_type == "intercom":
                        message_id = intercom_value(request.form)
                    elif trigger_type == "manualbell":
                        message_id = manual_bell_value(request.form,user)
                    trigger = sip_dialplan_trigger(
                        trigger_type, message_id, wakeup_trunk_id, disa_frequency,
                        play_stream_kind, play_stream_source,
                        disa_outbound=disa_outbound,
                        paging_mode=paging_mode,
                        asset_name=asset_name, user=user,
                    )
                except ValueError as exc:
                    trigger = ""
                    error = str(exc)
                duplicate = not error and route_exists(extension, partition, priority, row_id)
                if trigger_type not in {"page", "message", "panic"}:
                    group = ""
                if trigger_type == "panic":
                    passcode = ""
                if error:
                    pass
                elif not name or not extension:
                    error = "Enter a name and extension."
                elif not re.fullmatch(r"[0-9*#]+", extension):
                    error = "Extension can only contain 0-9, *, and #."
                elif trigger_type not in {"page", "message", "panic", "playasset", "playstream", "#testtone", "#echotest", "wakeup", "disa", "intercom", "manualbell"}:
                    error = "Choose a valid trigger."
                elif trigger_type == "disa" and disa_supervision and disa_frequency not in {"2600", "2400"}:
                    error = "Choose a valid DISA supervision frequency."
                elif trigger_type == "wakeup" and not wakeup.enabled(get_db_connection):
                    error = "Wake Up Calls is disabled."
                elif (trigger_type == "wakeup" and wakeup_trunk_id not in {"", wakeup.ORIGIN_TRUNK}
                      and wakeup_trunk_id not in wakeup_routes()):
                    error = "Choose a callback partition or direct trunk."
                elif trigger_type == "message" and not message_id:
                    error = "Choose a message."
                elif trigger_type in {"page", "message", "panic"} and not group:
                    error = "Choose at least one group."
                elif passcode and not re.fullmatch(r"[0-9A-D]+", passcode):
                    error = "Passcode can only contain 0-9 and A-D."
                elif duplicate:
                    error = "That extension and priority already exist in this partition."
                else:
                    write_route(partition, priority, name, extension, group, trigger, passcode,
                                row.get("speaker_id") if trigger == row.get("trigger") else None, row_id)
                    return sip_endpoint_saved(request, page, user)
                row.update({"name": name, "extension": extension, "group": group, "trigger": trigger,
                            "trigger_type": trigger_type, "message_id": message_id, "passcode": passcode,
                            "paging_mode": paging_mode, "asset_name": asset_name,
                            "play_stream_kind": play_stream_kind, "play_stream_source": play_stream_source,
                            "disa_supervision": disa_supervision, "disa_frequency": disa_frequency,
                            "disa_outbound": disa_outbound})
        if action == "delete":
            body = f'<form method="post" class="grid surface"><p class="meta">Delete {h(row.get("name") or endpoint_id)}?</p><button class="danger" type="submit">Delete Endpoint</button></form>'
            if error:
                body = f'<div class="error">{h(error)}</div>' + body
            return page("Endpoint Action", sip_form_frame(body), "endpoints", user)
        if kind == "trunk":
            auth_type = str(row.get("auth") or "IP").upper()
            hold_value = str(row.get("holdbehavior") or "passrtp").lower()
            if siptrunks_is_outbound_row(row):
                values = sip_outbound_trunk_form_values(row)
                values["name"] = str(row.get("name") or values["name"])
                values["username"] = str(row.get("username") or values["username"])
                values["password"] = str(row.get("password") or values["password"])
                values["callerid_number"] = str(row.get("callerid_number") or values["callerid_number"])
                values["callerid_name"] = str(row.get("callerid_name") or values["callerid_name"])
                values["outbound_nat"] = sip_clean_outbound_nat(row.get("outbound_nat") or values["outbound_nat"])
                body = sip_outbound_trunk_form_html(values, error, "Save SIP Trunk")
            else:
                options = "".join(
                    f'<option value="{h(value)}"{" selected" if hold_value == value else ""}>{h(label)}</option>'
                    for value, label in (("passrtp", "Pass RTP"), ("pausertp", "Pause RTP"), ("endcall", "End Call"))
                )
                if auth_type == "IP":
                    auth_fields = f'<div class="row"><label>IP Address</label><input class="control" name="ipaddr" value="{h(row.get("ipaddr"))}" required></div>'
                else:
                    from srv.web import password_field
                    auth_fields = f"""<div class="row"><label>Username</label><input class="control" name="username" value="{h(row.get("username"))}" required></div>
<div class="row"><label for="password">Password</label>{password_field.standalone(row.get("password") or "")}</div>
<div class="row"><label>IP Restriction</label><input class="control" name="ipaddr" value="{h(row.get("ipaddr") or "0.0.0.0")}" required></div>"""
                body = f"""<form method="post" class="grid surface">
<p class="meta">Current status: {h(siptrunks_status_label(row))}</p>
<div class="row"><label>Name</label><input class="control" name="name" value="{h(row.get("name"))}" required></div>
{auth_fields}<div class="row"><label>Hold Behavior</label><select class="control" name="holdbehavior">{options}</select></div>
<button type="submit">Save SIP Trunk</button></form>"""
                if error:
                    body = f'<div class="error">{h(error)}</div>' + body
        elif kind == "number":
            label = "Save FreePBX Destination" if self.freepbx_destination else "Save SIP Number Endpoint"
            number_values = values if request.method == "POST" else sip_number_form_values(row)
            body = sip_number_form_html(number_values, error, label, freepbx_destination=self.freepbx_destination)
        else:
            trigger_type, message_id = sip_split_dialplan_trigger(row.get("trigger"))
            trigger_type = row.get("trigger_type") or trigger_type
            _, disa_outbound = sip_routes.disa_options(str(row.get("trigger") or "").partition(":")[2])
            play_stream_kind, play_stream_source = ("network", "")
            if trigger_type == "playstream":
                play_stream_kind, _, play_stream_source = message_id.partition(":")
            if "play_stream_kind" in row:
                play_stream_kind = row.get("play_stream_kind") or "network"
                play_stream_source = row.get("play_stream_source") or ""
            message_id = row.get("message_id", message_id)
            values = {
                "name": str(row.get("name") or ""),
                "extension": str(row.get("extension") or ""),
                "group": str(row.get("group") or ""),
                "trigger_type": trigger_type,
                "paging_mode": row.get("paging_mode", "valet" if row.get("trigger") == "page:valet" else "live"),
                "message_id": message_id if trigger_type == "message" else "",
                "asset_name": row.get("asset_name", message_id if trigger_type == "playasset" else ""),
                "wakeup_trunk_id": message_id if trigger_type == "wakeup" else "",
                "play_stream_kind": play_stream_kind,
                "play_stream_source": play_stream_source,
                "disa_supervision": row.get("disa_supervision", trigger_type == "disa" and bool(message_id)),
                "disa_frequency": row.get("disa_frequency", message_id if trigger_type == "disa" else "2600"),
                "disa_outbound": row.get("disa_outbound", disa_outbound),
                "require_passcode": "1" if row.get("passcode") else "",
                "passcode": str(row.get("passcode") or ""),
            }
            body = extension_form({**row, **values}, request, "Save Extension", user)
            if error:
                body = f'<div class="error">{h(error)}</div>' + body
        if kind == "trunk" and action == "edit":
            body = insert_access_fields(body, request.form if request.method == "POST" else row)
        response = page("Endpoint Action", sip_form_frame(body), "endpoints", user)
        if kind == "trunk" and hasattr(response, "headers"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def render_settings(self, request, conn_factory, page, user):
        return page("SIP Trunk Settings", "<p>No additional settings are required for SIP trunks.</p>", "endpoints", user)


def sip_parse_datetime_value(value):
    if isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text.split(".", 1)[0], pattern)
        except ValueError:
            continue
    return None


def sip_output_vendor_overrides(metadata, module="siptrunks"):
    try:
        from broadcasts import parse_vendor_specific
    except Exception:
        return {}
    parsed = parse_vendor_specific((metadata or {}).get("vendor_specific") or "")
    value = parsed.get(module) or {}
    return value if isinstance(value, dict) else {}


def sip_output_alert_value(row):
    mode = sip_clean_alert_info_mode(row.get("alert_info_mode"))
    return str(row.get("alert_info_value") or "").strip() if mode == "custom" else SIP_ALERT_INFO_PRESETS.get(mode, "")


def sip_output_headers(row):
    if row.get("speaker_delay") is not None:
        from sip.intercom import speaker_headers
        if row.get("device_kind") == "phone":
            return speaker_headers(row.get("answer_method") or "combined", False)
        return speaker_headers(row.get("answer_method"), row.get("mute_mic"))
    return sip_clean_headers(row.get("headers_json"))


def sip_output_caller_values(row, metadata):
    if row.get("speaker_delay") is not None or (row.get("trunk_id") == freepbx.TRUNK and not row.get("freepbx_destination")):
        metadata = metadata or {}
        sender = str(metadata.get("sender") or "").strip()
        name = " ".join(str(metadata.get("name") or "").splitlines()).strip()
        return urllib.parse.quote(sender, safe="+*._!-"), name.replace("\\", "").replace("\0", "")
    overrides = sip_output_vendor_overrides(metadata, freepbx.MODULE if row.get("freepbx_destination") else "siptrunks")
    cid_number = str(row.get("cid_number") or "").strip()
    cnam_name = str(row.get("cnam_name") or "").strip()
    if str(row.get("allow_cid_override") or "0") in {"1", "true", "True"}:
        cid_number = str(overrides.get("cid_number") or cid_number).strip()
    if str(row.get("allow_cnam_override") or "0") in {"1", "true", "True"}:
        cnam_name = str(overrides.get("cnam_name") or cnam_name).strip()
    return cid_number, cnam_name


def sip_parse_rtp_payload(packet):
    if len(packet) < 12:
        return b""
    cc = packet[0] & 0x0F
    ext = (packet[0] & 0x10) >> 4
    offset = 12 + cc * 4
    if ext:
        if len(packet) < offset + 4:
            return b""
        ext_len = struct.unpack(">H", packet[offset + 2:offset + 4])[0]
        offset += 4 + ext_len * 4
    return packet[offset:] if offset < len(packet) else b""


def sip_latchable_rtp_packet(packet):
    if len(packet) < 12:
        return False
    if ((packet[:1] or b"\x00")[0] >> 6) != 2:
        return False
    packet_type = packet[1] if len(packet) > 1 else 0
    return not (192 <= packet_type <= 223)


class SipBroadcastRecorder:
    def __init__(self, stream_id):
        self.stream_id = str(stream_id or uuid.uuid4().hex)
        self.partial = bytearray()
        self.lock = threading.Lock()
        self.finished = threading.Event()
        self.runtime_dir = Path(tempfile.gettempdir()) / "openpagingserver-runtime"
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.runtime_dir / f"sip-broadcast-{self.stream_id}.s16le"
        self.handle = open(self.path, "wb")
        self.bytes_written = 0

    def write_audio(self, chunk):
        if self.finished.is_set():
            return
        data = bytes(chunk or b"")
        if not data:
            return
        with self.lock:
            self.partial.extend(data)
            while len(self.partial) >= SIP_OUTPUT_FRAME_BYTES:
                frame = bytes(self.partial[:SIP_OUTPUT_FRAME_BYTES])
                del self.partial[:SIP_OUTPUT_FRAME_BYTES]
                self.handle.write(frame)
                self.bytes_written += len(frame)
            self.handle.flush()

    def finish_input(self):
        with self.lock:
            if self.finished.is_set():
                return
            if self.partial:
                frame = bytes(self.partial).ljust(SIP_OUTPUT_FRAME_BYTES, b"\x00")
                self.handle.write(frame)
                self.bytes_written += len(frame)
                self.partial.clear()
            self.handle.flush()
            self.handle.close()
            self.finished.set()

    def cleanup(self):
        self.finish_input()
        try:
            self.path.unlink()
        except OSError:
            pass


def sip_rtp_socket_name(sock):
    try:
        host, port = sock.getsockname()[:2]
        return f"{host}:{port}"
    except Exception:
        return "unknown"


class SipRtpSender:
    def __init__(self, call):
        self.call = call
        if not hasattr(self.call, "rtp_sequence"):
            self.call.rtp_sequence = random.randrange(0, 65536)
        if not hasattr(self.call, "rtp_timestamp"):
            self.call.rtp_timestamp = random.randrange(0, 4294967296)
        if not hasattr(self.call, "rtp_ssrc"):
            self.call.rtp_ssrc = random.randrange(0, 4294967296)
        if not hasattr(self.call, "rtp_packets_sent"):
            self.call.rtp_packets_sent = 0
        if not hasattr(self.call, "rtp_packets_received"):
            self.call.rtp_packets_received = 0
        self.codec_encoder = None

    def call_finished(self):
        if bool(getattr(self.call, "released", False)):
            return True
        for attr in ("finished_event", "disconnected_event"):
            event = getattr(self.call, attr, None)
            if event is not None:
                try:
                    if event.is_set():
                        return True
                except Exception:
                    pass
        return False

    def learn_source(self, max_packets=4):
        if self.call_finished():
            return False
        if not getattr(self.call, "rtp_latching_enabled", False):
            return False
        sock = getattr(self.call, "rtp_socket", None)
        if sock is None:
            return False
        learned = False
        for _ in range(max(1, int(max_packets or 1))):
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
            try:
                source_port = int(addr[1] or 0)
            except Exception:
                source_port = 0
            current_port = int(getattr(self.call, "remote_media_port", 0) or 0)
            if (
                not source_ip
                or source_port <= 0
                or not sip_latchable_rtp_packet(packet)
                or (current_port > 0 and current_port % 2 == 0 and source_port == current_port + 1 and source_port % 2 == 1)
            ):
                continue
            old_ip = str(getattr(self.call, "remote_media_ip", "") or "")
            old_port = int(getattr(self.call, "remote_media_port", 0) or 0)
            if (source_ip, source_port) == (old_ip, old_port) and packet[1] & 0x7F == getattr(self.call, "telephone_event_payload", None):
                payload = sip_parse_rtp_payload(packet)
                event = (packet[4:12], payload[:1])
                if len(payload) >= 4 and event != self.call.replay_rtp_event:
                    self.call.replay_rtp_event = event
                    if payload[0] == 1 and not payload[1] & 0x80:
                        self.call.note_replay_digit()
            self.call.remote_media_ip = source_ip
            self.call.remote_media_port = source_port
            self.call.rtp_packets_received = int(getattr(self.call, "rtp_packets_received", 0) or 0) + 1
            if (old_ip, old_port) != (source_ip, source_port) or self.call.rtp_packets_received <= 3 or self.call.rtp_packets_received % 50 == 0:
                page_debug(
                    f"sip rtp learned call={getattr(self.call, 'call_id', '')} "
                    f"packet={self.call.rtp_packets_received} old={old_ip}:{old_port} "
                    f"new={source_ip}:{source_port} local={sip_rtp_socket_name(sock)} bytes={len(packet)}"
                )
            learned = True
        return learned

    def prime(self, frame_count=12):
        for _ in range(max(0, int(frame_count))):
            if not self.send_frame(SIP_OUTPUT_SILENCE_FRAME):
                break
            time.sleep(0.02)

    def send_frame(self, payload):
        if self.call_finished():
            return False
        self.learn_source()
        if not self.call.remote_media_ip or not self.call.remote_media_port:
            return False
        codec = str(getattr(self.call, "negotiated_codec", "") or "PCMU").upper()
        codec_info = SIP_EDGE_CODEC_PAYLOADS.get(codec) or SIP_EDGE_CODEC_PAYLOADS["PCMU"]
        try:
            payload_type = int(getattr(self.call, "negotiated_payload_type", codec_info.get("payload_type", 0)))
        except (TypeError, ValueError):
            payload_type = int(codec_info.get("payload_type", 0))
        if not 0 <= payload_type <= 127:
            payload_type = int(codec_info.get("payload_type", 0))
        encoded, self.codec_encoder = encode_edge_rtp_payload(
            codec,
            normalize_endpoint_pcm_frame(payload or SIP_OUTPUT_SILENCE_FRAME, accept_legacy_ulaw=True),
            encoder_state=self.codec_encoder,
        )
        if not encoded:
            return True
        packet = struct.pack(
            "!BBHII",
            0x80,
            payload_type & 0x7F,
            int(self.call.rtp_sequence) & 0xFFFF,
            int(self.call.rtp_timestamp) & 0xFFFFFFFF,
            int(self.call.rtp_ssrc) & 0xFFFFFFFF,
        ) + encoded
        try:
            self.call.rtp_socket.sendto(packet, (self.call.remote_media_ip, int(self.call.remote_media_port)))
        except OSError as exc:
            page_debug(
                f"sip rtp send failed call={getattr(self.call, 'call_id', '')} "
                f"local={sip_rtp_socket_name(getattr(self.call, 'rtp_socket', None))} "
                f"remote={self.call.remote_media_ip}:{int(self.call.remote_media_port)} error={exc}"
            )
            return False
        self.call.rtp_packets_sent = int(getattr(self.call, "rtp_packets_sent", 0) or 0) + 1
        if self.call.rtp_packets_sent <= 3 or self.call.rtp_packets_sent % 50 == 0:
            page_debug(
                f"sip rtp sent call={getattr(self.call, 'call_id', '')} "
                f"packet={self.call.rtp_packets_sent} local={sip_rtp_socket_name(self.call.rtp_socket)} "
                f"remote={self.call.remote_media_ip}:{int(self.call.remote_media_port)} bytes={len(packet)}"
            )
        self.call.rtp_sequence = (int(self.call.rtp_sequence) + 1) & 0xFFFF
        self.call.rtp_timestamp = (int(self.call.rtp_timestamp) + int(codec_info.get("samples_per_frame", 160))) & 0xFFFFFFFF
        return True

    def close(self):
        codec = str(getattr(self.call, "negotiated_codec", "") or "PCMU").upper()
        if codec == "G722" and self.codec_encoder is not None and not self.call_finished():
            self.send_frame(SIP_OUTPUT_SILENCE_FRAME)
        closer = getattr(self.codec_encoder, "close", None)
        if callable(closer):
            closer()
        self.codec_encoder = None


class SipOutputSession:
    def __init__(self, row, metadata, recorder, on_ready, on_done, module_name="siptrunks", stream_id=""):
        self.row = dict(row or {})
        self.metadata = dict(metadata or {})
        self.recorder = recorder
        self.on_ready = on_ready
        self.on_done = on_done
        self.module_name = str(module_name or "siptrunks")
        self.stream_id = str(stream_id or "")
        self.mode = sip_clean_output_mode(self.row.get("mode"))
        public = public_message_values(self.metadata.get("public_message")) or {}
        self.public_audio = public.get("audio") if self.row.get("message_audience") == "public" else ""
        self.stop_event = threading.Event()
        self.input_finished = threading.Event()
        self.ready_sent = False
        self.call = None
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.live_lock = threading.Lock()
        self.live_frames = deque()

    def start(self):
        self.thread.start()

    def receive_audio(self, chunk):
        if self.mode != SIP_OUTPUT_MODE_PAGE or self.public_audio or self.stop_event.is_set():
            return
        data = coerce_endpoint_pcm_audio(chunk)
        if not data:
            return
        with self.live_lock:
            for offset in range(0, len(data), SIP_OUTPUT_FRAME_BYTES):
                frame = data[offset:offset + SIP_OUTPUT_FRAME_BYTES]
                if len(frame) < SIP_OUTPUT_FRAME_BYTES:
                    frame = frame.ljust(SIP_OUTPUT_FRAME_BYTES, b"\x00")
                self.live_frames.append(frame)
            if len(self.live_frames) > LIVE_AUDIO_MAX_BUFFER_FRAMES:
                drop = len(self.live_frames) - LIVE_AUDIO_TARGET_BUFFER_FRAMES
                for _ in range(drop):
                    self.live_frames.popleft()
                log(
                    f"siptrunks live audio trim stream={self.stream_id} "
                    f"dropped_frames={drop}"
                )

    def finish_input_stream(self):
        self.input_finished.set()

    def stop(self):
        self.stop_event.set()
        self.input_finished.set()
        if self.call is not None:
            try:
                self.call.hangup()
            except Exception:
                pass

    def should_retry_after_finish(self):
        broadcast_id = str(self.metadata.get("broadcast_id") or "").strip()
        expires_rule = str(self.metadata.get("expires_rule") or "").strip().lower()
        expires_at = sip_parse_datetime_value(self.metadata.get("expires"))
        if expires_at and datetime.now() >= expires_at:
            return False
        if not broadcast_id:
            return not self.recorder.finished.is_set()
        record = fetch_active_broadcast(broadcast_id)
        if record is None:
            return False
        if message_expiration_is_immediate(expires_rule) and self.recorder.finished.is_set():
            return False
        return True

    def amd_average_energy(self, payload):
        if len(payload) < SIP_OUTPUT_FRAME_BYTES:
            return 0.0
        samples = self.amd_linear_samples(payload)
        return (sum(abs(sample) for sample in samples) / len(samples)) if samples else 0.0

    def amd_linear_samples(self, payload):
        if len(payload) < SIP_OUTPUT_FRAME_BYTES:
            return []
        return [
            int((left + right) / 2)
            for left, right in struct.iter_unpack("<hh", payload[:SIP_OUTPUT_FRAME_BYTES])
        ]

    def amd_goertzel_power(self, samples, frequency, sample_rate=float(ENDPOINT_PCM_SAMPLE_RATE)):
        if not samples:
            return 0.0
        coeff = 2.0 * math.cos((2.0 * math.pi * float(frequency)) / float(sample_rate))
        prev = 0.0
        prev2 = 0.0
        for sample in samples:
            current = float(sample) + (coeff * prev) - prev2
            prev2 = prev
            prev = current
        return (prev2 * prev2) + (prev * prev) - (coeff * prev * prev2)

    def amd_beep_detected(self, payload, average_energy):
        if average_energy < SIP_AMD_BEEP_MIN_ENERGY:
            return False
        samples = self.amd_linear_samples(payload)
        if not samples:
            return False
        total_power = 0.0
        for sample in samples:
            total_power += float(sample) * float(sample)
        if total_power <= 0.0:
            return False
        strongest_ratio = 0.0
        for frequency in SIP_AMD_BEEP_FREQUENCIES:
            ratio = self.amd_goertzel_power(samples, frequency) / total_power
            if ratio > strongest_ratio:
                strongest_ratio = ratio
        return strongest_ratio >= SIP_AMD_BEEP_POWER_RATIO

    def detect_answering_machine(self, call, listen_seconds=SIP_AMD_LISTEN_SECONDS):
        deadline = time.time() + max(0.5, float(listen_seconds))
        noise_floor = 120.0
        current_speech_ms = 0
        longest_speech_ms = 0
        total_speech_ms = 0
        silence_after_speech_ms = 0
        beep_run_ms = 0
        speech_segments = []

        def finish_segment():
            nonlocal current_speech_ms, longest_speech_ms
            if current_speech_ms <= 0:
                return
            if current_speech_ms > longest_speech_ms:
                longest_speech_ms = current_speech_ms
            speech_segments.append(current_speech_ms)
            current_speech_ms = 0

        def human_greeting_detected():
            first_segment_ms = speech_segments[0] if speech_segments else 0
            return (
                first_segment_ms >= SIP_AMD_HUMAN_MIN_GREETING_MS
                and first_segment_ms <= SIP_AMD_HUMAN_MAX_GREETING_MS
                and total_speech_ms <= SIP_AMD_HUMAN_TOTAL_MS
                and silence_after_speech_ms >= SIP_AMD_HUMAN_PAUSE_MS
            )

        def machine_greeting_detected():
            return (
                longest_speech_ms >= SIP_AMD_MACHINE_AFTER_PAUSE_MS
                or total_speech_ms >= SIP_AMD_MACHINE_TOTAL_MS
            )

        codec = str(getattr(call, "negotiated_codec", "") or "PCMU")
        decoder_state = None
        try:
            while time.time() < deadline and not self.stop_event.is_set():
                try:
                    packet, addr = call.rtp_socket.recvfrom(4096)
                except socket.timeout:
                    if current_speech_ms > 0:
                        finish_segment()
                    if speech_segments:
                        silence_after_speech_ms += SIP_AMD_TIMEOUT_STEP_MS
                        if human_greeting_detected():
                            return False
                        if machine_greeting_detected():
                            return True
                    continue
                except OSError:
                    return False
                if not sip_latchable_rtp_packet(packet):
                    continue
                if getattr(call, "rtp_latching_enabled", False) and addr and len(addr) >= 2:
                    source_ip = str(addr[0] or "").strip()
                    source_port = int(addr[1] or 0)
                    if source_ip and source_port > 0:
                        call.remote_media_ip = source_ip
                        call.remote_media_port = source_port
                payload, decoder_state = decode_edge_rtp_payload(
                    codec, sip_parse_rtp_payload(packet), decoder_state
                )
                if len(payload) < SIP_OUTPUT_FRAME_BYTES:
                    continue
                average = self.amd_average_energy(payload)
                if self.amd_beep_detected(payload, average):
                    beep_run_ms += SIP_AMD_FRAME_MS
                    if beep_run_ms >= SIP_AMD_BEEP_MS:
                        return True
                else:
                    beep_run_ms = 0
                voice_threshold = max(SIP_AMD_MIN_VOICE_AVERAGE, noise_floor * SIP_AMD_NOISE_MULTIPLIER)
                is_voice = average >= voice_threshold
                if is_voice:
                    current_speech_ms += SIP_AMD_FRAME_MS
                    total_speech_ms += SIP_AMD_FRAME_MS
                    silence_after_speech_ms = 0
                    if current_speech_ms >= SIP_AMD_MACHINE_CONTINUOUS_MS:
                        return True
                else:
                    noise_floor = (noise_floor * 0.9) + (average * 0.1)
                    if current_speech_ms > 0:
                        finish_segment()
                    if speech_segments:
                        silence_after_speech_ms += SIP_AMD_FRAME_MS
                        if human_greeting_detected():
                            return False
                        if machine_greeting_detected():
                            return True
            finish_segment()
            if longest_speech_ms >= SIP_AMD_MACHINE_AFTER_PAUSE_MS or total_speech_ms >= SIP_AMD_MACHINE_TOTAL_MS:
                return True
            return False
        finally:
            closer = getattr(decoder_state, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    pass

    def next_page_frame(self):
        with self.live_lock:
            if self.live_frames:
                return self.live_frames.popleft()
        return SIP_OUTPUT_SILENCE_FRAME

    def playback_page_audio(self, call):
        sender = SipRtpSender(call)
        if not self.input_finished.is_set():
            sender.prime(frame_count=3)
        next_send = time.monotonic()
        while not self.stop_event.is_set():
            if self.input_finished.is_set():
                with self.live_lock:
                    if not self.live_frames:
                        break
            if not sender.send_frame(self.next_page_frame()):
                break
            next_send += 0.02
            sleep_for = next_send - time.monotonic()
            if sleep_for > 0:
                time.sleep(sleep_for)
            else:
                next_send = time.monotonic()
        sender.close()

    def play_frames(self, sender, frames, *, replay_event=None, deadline=None):
        next_send = time.monotonic()
        for frame in frames:
            if self.stop_event.is_set() or sender.call_finished():
                return False
            if replay_event is not None and (replay_event.is_set() or time.monotonic() >= deadline):
                return True
            if not sender.send_frame(frame):
                return False
            next_send = max(next_send + 0.02, time.monotonic())
            if self.stop_event.wait(max(0, next_send - time.monotonic())):
                return False
        return not sender.call_finished() and not self.stop_event.is_set()

    def recording_frames(self):
        with open(self.recorder.path, "rb") as handle:
            while not self.stop_event.is_set():
                finished = self.recorder.finished.is_set()
                frame = handle.read(SIP_OUTPUT_FRAME_BYTES)
                if frame:
                    yield frame.ljust(SIP_OUTPUT_FRAME_BYTES, b"\x00")
                elif finished:
                    return
                else:
                    yield SIP_OUTPUT_SILENCE_FRAME

    def play_audio_entries(self, call, entries):
        sender = SipRtpSender(call)
        try:
            with contextlib.closing(endpoint_pcm_audio_frames(entries)) as frames:
                return self.play_frames(sender, frames)
        finally:
            sender.close()

    def prompt_frames(self, value, default_name):
        if value == "default":
            path = BASE_DIR / "sip" / "audio" / default_name
            if path.is_file():
                yield from endpoint_pcm_audio_frames(str(path))
        elif value and value.startswith("asset/"):
            name = value.removeprefix("asset/")
            if name and name == Path(name).name:
                path = Path(os.getenv("ASSET_PATH", "/var/lib/openpagingserver/assets")) / name
                if path.is_file():
                    yield from endpoint_pcm_audio_frames(name, resolve_file=lambda _: path)

    def announcement_frames(self):
        selection = self.row.get("announcement_prompt")
        if not selection:
            return
        priority = self.metadata.get("priority")
        tier = {"high": 1, "emergency": 2}.get(str(priority or "").strip().lower(), 0)
        _, _, default_name = SIP_ANNOUNCEMENT_TIERS[tier]
        if selection.startswith("asset/"):
            for index in sorted(range(len(SIP_ANNOUNCEMENT_TIERS)), key=lambda index: abs(index - tier)):
                field, _, _ = SIP_ANNOUNCEMENT_TIERS[index]
                with contextlib.closing(self.prompt_frames(self.row.get(field), default_name)) as frames:
                    first = next(frames, None)
                    if first is not None:
                        yield first
                        yield from frames
                        return
        yield from self.prompt_frames("default", default_name)

    def playback_silence(self, sender, seconds):
        return self.play_frames(sender, itertools.repeat(SIP_OUTPUT_SILENCE_FRAME, math.ceil(max(0, seconds) * 50)))

    def playback_telephone_audio(self, call, answered_at):
        sender = SipRtpSender(call)
        replay = bool(self.row.get("replay_prompt"))
        try:
            answer_delay = sip_clean_playback_delay(self.row.get("answer_delay"), 1)
            if not self.playback_silence(sender, answered_at + answer_delay - time.monotonic()):
                return
            with contextlib.closing(self.announcement_frames()) as frames:
                first_frame = next(frames, None)
                if first_frame is not None:
                    if not self.play_frames(sender, itertools.chain((first_frame,), frames)):
                        return
                    announcement_delay = sip_clean_playback_delay(self.row.get("announcement_delay"), 3)
                    if not self.playback_silence(sender, announcement_delay):
                        return
            while not self.stop_event.is_set():
                message = endpoint_pcm_audio_frames(self.public_audio) if self.public_audio else self.recording_frames()
                with contextlib.closing(message) as frames:
                    if not self.play_frames(sender, frames) or not replay:
                        return
                call.replay_requested.clear()
                deadline = time.monotonic() + 15
                call.replay_deadline = deadline
                try:
                    with contextlib.closing(self.prompt_frames(self.row.get("replay_prompt"), "replaymsg.wav")) as frames:
                        if not self.play_frames(sender, frames, replay_event=call.replay_requested, deadline=deadline):
                            return
                    while not call.replay_requested.is_set() and time.monotonic() < deadline:
                        if not self.play_frames(sender, (SIP_OUTPUT_SILENCE_FRAME,)):
                            return
                finally:
                    call.replay_deadline = 0
                if not call.replay_requested.is_set():
                    return
        finally:
            sender.close()

    def place_call(self, answer_timeout):
        import sip.index as sip_index

        cid_number, cnam_name = sip_output_caller_values(self.row, self.metadata)
        trunk_id = str(self.row.get("trunk_id") or "").strip()
        if not trunk_id:
            raise RuntimeError("SIP output row is missing trunk_id")
        log(
            f"siptrunks place_call row_id={self.row.get('id')} trunk_id={trunk_id} "
            f"number={self.row.get('number')} mode={self.mode}"
        )
        trunk_fallback = {
            "id": trunk_id,
            "name": self.row.get("trunk_name"),
            "status": self.row.get("trunk_status"),
            "auth": self.row.get("trunk_auth"),
            "trunk_type": self.row.get("trunk_trunk_type"),
            "username": self.row.get("trunk_username"),
            "password": self.row.get("trunk_password"),
            "ipaddr": self.row.get("trunk_ipaddr"),
            "servers_json": self.row.get("trunk_servers_json"),
            "outbound_nat": self.row.get("trunk_outbound_nat"),
            "connected_server": self.row.get("trunk_connected_server"),
            "connected_transport": self.row.get("trunk_connected_transport"),
        }
        cancel_event = self.input_finished if self.mode == SIP_OUTPUT_MODE_PAGE and not self.public_audio else self.stop_event
        return sip_index.sip_server.place_outbound_call(
            trunk_id,
            self.row.get("number"),
            caller_id_number=cid_number,
            caller_id_name=cnam_name,
            alert_info_value=sip_output_alert_value(self.row),
            custom_headers=sip_output_headers(self.row),
            answer_timeout=answer_timeout,
            trunk_fallback=trunk_fallback,
            cancel_event=cancel_event,
        )

    def run_page_mode(self):
        answer_timeout = 10
        call = self.place_call(answer_timeout)
        self.call = call
        if not getattr(call, "answered", False):
            return
        if self.module_name == freepbx.MODULE and not self.row.get("freepbx_destination") and self.stop_event.wait(1.5):
            return
        if self.module_name in DEVICE_MODULES:
            from sip.intercom import await_media
            delay = 0 if self.row.get("device_kind") == "phone" else self.row["speaker_delay"]
            if not await_media(call, delay, self.stop_event):
                return
        if not self.ready_sent:
            self.ready_sent = True
            self.on_ready(self)
        if self.public_audio:
            self.play_audio_entries(call, self.public_audio)
        else:
            self.playback_page_audio(call)

    def run_telephone_mode(self):
        answer_timeout = sip_clean_answer_timeout(self.row.get("answer_timeout") or 45)
        timeout_retries = sip_clean_retry_limit(self.row.get("answer_timeout_retry_limit") or 0)
        timeout_delay = sip_clean_retry_delay(self.row.get("answer_timeout_retry_delay") or 5)
        amd_enabled = str(self.row.get("amd_enabled") or "0") in {"1", "true", "True"}
        amd_action = str(self.row.get("amd_action") or "hangup").strip().lower()
        amd_retry_limit = sip_clean_retry_limit(self.row.get("amd_retry_limit") or 0)
        amd_retry_delay = sip_clean_retry_delay(self.row.get("amd_retry_delay") or 5)
        timeout_attempts = 0
        amd_attempts = 0
        while not self.stop_event.is_set():
            call = self.place_call(answer_timeout)
            answered_at = time.monotonic()
            self.call = call
            if self.stop_event.is_set():
                return
            if not getattr(call, "answered", False):
                reason = str(getattr(call, "failure_reason", "") or "").lower()
                if "timed out" in reason and timeout_attempts < timeout_retries and self.should_retry_after_finish():
                    timeout_attempts += 1
                    self.stop_event.wait(timeout_delay)
                    continue
                return
            if not self.ready_sent:
                self.ready_sent = True
                self.on_ready(self)
            primer = SipRtpSender(call)
            try:
                primer.prime()
            finally:
                primer.close()
            if amd_enabled and self.detect_answering_machine(call):
                call.hangup("Answering machine detected")
                if amd_action == "redial" and amd_attempts < amd_retry_limit and self.should_retry_after_finish():
                    amd_attempts += 1
                    self.stop_event.wait(amd_retry_delay)
                    continue
                return
            self.playback_telephone_audio(call, answered_at)
            return

    def run(self):
        try:
            if self.mode == SIP_OUTPUT_MODE_PAGE:
                self.run_page_mode()
            else:
                self.run_telephone_mode()
        except Exception as exc:
            log(f"siptrunks session_error row_id={self.row.get('id')} mode={self.mode} error={exc}")
            if self.stream_id and self.module_name not in DEVICE_MODULES:
                mark_failed(self.module_name, self.stream_id)
        finally:
            try:
                if self.call is not None and self.call.answered:
                    self.call.hangup()
            finally:
                self.on_done(self)


class SipTrunksStreamState:
    def __init__(self, module_name, stream_id, metadata, on_empty):
        self.module_name = module_name
        self.stream_id = stream_id
        self.metadata = dict(metadata or {})
        self.on_empty = on_empty
        self.recorder = SipBroadcastRecorder(stream_id)
        self.sessions = []
        self.lock = threading.Lock()
        self.page_pending = 0
        self.any_ready = False
        self.ready_marked = False

    def add_session(self, session):
        with self.lock:
            self.sessions.append(session)
            if session.mode == SIP_OUTPUT_MODE_PAGE:
                self.page_pending += 1

    def mark_nonblocking_ready(self):
        should_mark = False
        with self.lock:
            if not self.ready_marked and self.page_pending <= 0:
                self.ready_marked = True
                should_mark = True
        if should_mark:
            mark_ready(self.module_name, self.stream_id)

    def session_ready(self, session):
        should_mark = False
        with self.lock:
            self.any_ready = True
            if session.mode == SIP_OUTPUT_MODE_PAGE and self.page_pending > 0:
                self.page_pending -= 1
            if not self.ready_marked and self.page_pending <= 0:
                self.ready_marked = True
                should_mark = True
        if should_mark:
            mark_ready(self.module_name, self.stream_id)

    def session_done(self, session):
        empty = False
        should_mark = False
        with self.lock:
            if session.mode == SIP_OUTPUT_MODE_PAGE and not session.ready_sent and self.page_pending > 0:
                self.page_pending -= 1
                if not self.ready_marked and self.page_pending <= 0:
                    self.ready_marked = True
                    should_mark = True
            self.sessions = [item for item in self.sessions if item is not session]
            empty = not self.sessions
        if should_mark:
            if self.module_name in DEVICE_MODULES and not self.any_ready:
                mark_failed(self.module_name, self.stream_id)
            else:
                mark_ready(self.module_name, self.stream_id)
        if empty:
            self.recorder.cleanup()
            self.on_empty(self.stream_id)

    def receive_audio(self, chunk):
        pcm = coerce_endpoint_pcm_audio(chunk)
        if not pcm:
            return
        if self.module_name not in DEVICE_MODULES:
            self.recorder.write_audio(pcm)
        with self.lock:
            sessions = list(self.sessions)
        for session in sessions:
            session.receive_audio(pcm)

    def finish_input(self):
        with self.lock:
            sessions = list(self.sessions)
        for session in sessions:
            session.finish_input_stream()
        self.recorder.finish_input()

    def stop_all(self):
        self.recorder.finish_input()
        with self.lock:
            sessions = list(self.sessions)
        for session in sessions:
            session.stop()


def wakeup_routes():
    options = {f"partition:{p['id']}":p["name"] for p in sorted(partitions(), key=lambda p: p["id"] != 1)}
    options.update({str(t["id"]):f"Direct Trunk: {t['name']}" for t in sip_trunk_output_choices()})
    return options


def outbound_route_form(key, action, request, page, user):
    rows = sip_query_all("SELECT * FROM sip_outbound_routes WHERE id=%s", (key,)) if key else [{}]
    if not rows:
        return page("Outbound Route", "Route not found.", "endpoints", user, status=404)
    row = rows[0]
    form = request.form
    trunks = {str(t["id"]): t["name"] for t in sip_trunk_output_choices()}
    name = form.get("name", row.get("name","")).strip()
    trunk = form.get("trunk_id", str(row.get("trunk_id","")))
    cid = form.get("caller_id", row.get("caller_id") or "").strip()
    override = form.get("override_cid") if form else bool(cid)
    numbers = form.get("patterns", row.get("patterns","").replace(" ","\n"))
    error = ""
    if request.method == "POST":
        if action == "delete":
            execute_dialplan_change("DELETE FROM sip_outbound_routes WHERE id=%s", (key,))
            return sip_endpoint_saved(request,page,user)
        try:
            selected, priority = route_values(form)
            if not name or len(name) > 100 or trunk not in trunks:
                raise ValueError("Enter a name and choose a trunk.")
            if override and not re.fullmatch(r"\+?[0-9A-Za-z*_.-]{1,99}",cid):
                raise ValueError("Enter a valid caller ID number.")
            data = (name," ".join(sip_routes.patterns(numbers)),trunk,",".join(selected),priority,cid if override else None)
            if key:
                execute_dialplan_change("UPDATE sip_outbound_routes SET name=%s,patterns=%s,trunk_id=%s,partition_ids=%s,priority=%s,caller_id=%s WHERE id=%s", (*data,key))
            else:
                execute_dialplan_change("INSERT INTO sip_outbound_routes (name,patterns,trunk_id,partition_ids,priority,caller_id) VALUES (%s,%s,%s,%s,%s,%s)", data)
            return sip_endpoint_saved(request,page,user)
        except ValueError as exc:
            error = str(exc)
    options = "".join(f'<option value="{k}"{" selected" if k==trunk else ""}>{h(v)}</option>' for k,v in trunks.items())
    row["selected_partitions"] = (row.get("partition_ids") or "1").split(",")
    fields = f"""<div role="alert">{h(error)}</div>
<div class="row"><label>Name</label><input class="control" name="name" value="{h(name)}" maxlength="100" required></div>
<div class="row"><label>Dial patterns</label><textarea class="control" name="patterns" rows="4" required>{h(numbers)}</textarea>
<span class="hint">One per line. X matches one digit. A final period matches one or more digits. For example, 8XXX or 9. Numbers are sent unchanged. Trunk callers can use these routes through a DISA extension with outbound access enabled.</span></div>
<div class="row"><label>Trunk</label><select class="control" name="trunk_id" required><option value="">Choose a trunk</option>{options}</select></div>
{choice("override_cid",1,"Override caller ID",override)}
<div id="routeCaller"><label>Caller ID number</label><input class="control" name="caller_id" maxlength="100" required value="{h(cid)}"></div>
<script>(()=>{{const box=document.querySelector('[name=override_cid]'),field=document.getElementById('routeCaller');
box.onchange=()=>field.hidden=field.querySelector('input').disabled=!box.checked;box.onchange()}})()</script>
{route_fields(form or row)}<button class="button">Save Route</button>"""
    if action == "delete":
        fields = f'<p>Delete {h(name)}?</p><button class="danger">Delete</button>'
    return page("Outbound Route",sip_form_frame(f'<form method="post" class="grid form-surface">{fields}</form>'),"endpoints",user)


class DialplanWeb(BuiltinSipTrunksWeb):
    def forms(self):
        return {"dialplan": {"label": "Extensions", "description": "Route a number to a SIP trigger."},
                "route": {"label":"Outbound Routes","description":"Route device calls and enabled DISA calls through a SIP trunk by number, partition and priority."},
                "transparent": {"label": transparent.LABEL, "description": "Route calls between SIP trunks."},
                "partition": {"label": "Partitions", "description": "Control which extensions callers can reach."}}


DEVICE_MODULE = {"speaker":"sipspeakers", "ata":"sipatas", "phone":"sipconsoles", "consoleata":"sipconsoles"}
DEVICE_LABEL = {"speaker":"Generic (User-managed)", "ata":"Generic ATA (User-managed)",
                "phone":"Generic IP Phone (User-managed)", "consoleata":"Generic ATA (User-managed)"}
DEVICE_MODULES = set(DEVICE_MODULE.values())
SIP_MODULES = {"dialplan":"Dialplan", "sipspeakers":"SIP Speakers and Intercoms", "sipconsoles":"SIP Consoles",
               "sipatas":"SIP ATAs"}
BUILTIN_ENDPOINT_MODULES = {
    *SIP_MODULES, "siptrunks", freepbx.MODULE, MULTICAST_RTP_MODULE, HTTP_REQUEST_MODULE, SERVICE_MONITOR_MODULE,
    SOUND_CARD_MODULE, cap.MODULE, save_to_file.MODULE, web_widget.MODULE, night_ringer.MODULE,
}


class SpeakerWeb(BuiltinSipTrunksWeb):
    def __init__(self, module="sipspeakers"):
        self.module = module

    def forms(self):
        descriptions = {"speaker":"Configure a SIP speaker or intercom manually.", "ata":"Register an analog telephone adapter.",
                        "phone":"Use the extension as the SIP username.", "consoleata":"Place calls and send pages from an analog phone. Cannot receive broadcasts."}
        forms = {"generic" if kind=="speaker" else kind:dict(label=DEVICE_LABEL[kind],description=descriptions[kind])
                for kind,module in DEVICE_MODULE.items() if module==self.module}
        for key, template in provisioning.templates().items():
            if DEVICE_MODULE[template["kind"]] == self.module:
                forms[key] = dict(label=template["label"], description=template.get("description", ""))
        return forms


def broadcast_device(row):
    return row.get("device_kind") != "consoleata" and row.get("prov_port") != 0 and not row.get("intercom_only")


class DialplanRuntime:
    module = "dialplan"

    def get_endpoint_status(self):
        return sip_directory_status(self.module)


class NightRingerEndpoint:
    def forms(self):
        return {
            night_ringer.TRUNK_BLF: {"label": "Trunk BLF", "description": "Trigger night ringer using a BLF through a trunk"},
            night_ringer.TRUNK_EXTENSION: {
                "label": "Trunk Extension",
                "description": 'Trigger night ringer using a trunk extension trigged using a hunt/ring group, "follow-me" rule, etc on your phone system',
            },
        }

    def get_endpoint_status(self):
        from sip.index import sip_server

        items = []
        now = datetime.now()
        with sip_server.lock:
            ringing_extensions = {call["row"]["id"] for call in sip_server.night_ringers.extension_calls.values()
                                  if call["playback"].stop is not None}
        for row in night_ringer.rows():
            entry = sip_server.night_ringers.monitors.get((str(row["trunk_id"]), row["number"]), {})
            extension = bool(row.get("extension_route_id"))
            if row.get("disabled"):
                status, status_state = "Disabled", "disabled"
            elif not night_ringer_schedule.allows(night_ringer_schedule.load(row.get("active_schedule")), now):
                status, status_state = "Inactive per schedule", "unchecked"
            elif extension:
                status, status_state = ("Ringing", "offline") if row["id"] in ringing_extensions else ("Idle", "online")
            elif row["id"] in entry.get("ringing", ()):
                status, status_state = "Ringing", "offline"
            elif entry.get("status") in {"Idle", "In Use", "Ringing"}:
                status, status_state = "Idle", "online"
            else:
                status, status_state = entry.get("status", "Checking BLF…"), "unchecked"
            items.append(dict(id=str(row["id"]), name=row["name"], address=row["number"],
                              type="Trunk Extension" if extension else "Trunk BLF",
                              direction="Input", output_capable=False, bell_capable=False,
                              status=status, status_state=status_state))
        return dict(module=night_ringer.MODULE, name=night_ringer.NAME, display_name=night_ringer.NAME,
                    description=night_ringer.DESCRIPTION, input_type="Input", system_builtin=True, enabled=True,
                    loaded=True, trusted=True, can_load=True, input_capable=True, output_capable=False, endpoints=items)

    def render_form(self, form_type, request, conn_factory, page, user):
        return self.form(request, page, user, extension=form_type == night_ringer.TRUNK_EXTENSION)

    def render_action(self, action, endpoint_id, request, conn_factory, page, user):
        if request.method == "GET" and request.args.get("sip_saved") == "1":
            return sip_endpoint_saved(request, page, user)
        night_ringer.ensure_schema()
        rows = sip_query_all(
            f"SELECT n.*,d.partition_id,d.priority FROM night_ringers n "
            f"LEFT JOIN `{SIP_DIALPLAN_TABLE}` d ON d.id=n.extension_route_id WHERE n.id=%s",
            (endpoint_id,),
        ) if endpoint_id.isdecimal() else []
        if not rows:
            return page(night_ringer.NAME, "Night Ringer not found.", "endpoints", user, status=404)
        row = rows[0]
        if action == "edit":
            return self.form(request, page, user, row, extension=bool(row.get("extension_route_id")))
        if request.method == "POST":
            if row.get("extension_route_id"):
                with sip_endpoint_write_lock() as acquired:
                    if not acquired:
                        return page(night_ringer.NAME, "Another SIP endpoint is being saved.", "endpoints", user, status=503)
                    with dialplan_write() as cur:
                        cur.execute(f"DELETE FROM `{SIP_DIALPLAN_TABLE}` WHERE id=%s AND `trigger`=%s",
                                    (row["extension_route_id"], f"nightringer:{row['id']}"))
                        cur.execute("DELETE FROM night_ringers WHERE id=%s", (row["id"],))
            else:
                sip_execute("DELETE FROM night_ringers WHERE id=%s", (row["id"],))
            return sip_endpoint_saved(request, page, user)
        return page(night_ringer.NAME, sip_form_frame(
            f'<form method="post"><p>Delete {h(row["name"])}?</p><button class="danger">Delete</button></form>'
        ), "endpoints", user)

    def save_extension(self, request, row, params):
        partition, priority = route_values(request.form)
        if len(partition) != 1:
            raise ValueError("Choose a partition.")
        name, _, number, *_ = params
        with sip_endpoint_write_lock() as acquired:
            if not acquired:
                raise ValueError("Another SIP endpoint is being saved.")
            with dialplan_write() as cur:
                route_id = row.get("extension_route_id") if row else None
                cur.execute(
                    f"SELECT id FROM `{SIP_DIALPLAN_TABLE}` WHERE partition_id=%s AND extension IN (%s,%s) AND id<>%s",
                    (partition[0], number, number.replace("#", "%23"), route_id or 0),
                )
                if cur.fetchone():
                    raise ValueError("That extension is already in use in this partition.")
                if row:
                    cur.execute("SELECT id FROM night_ringers WHERE id=%s FOR UPDATE", (row["id"],))
                    if not cur.fetchone():
                        raise ValueError("Night Ringer not found.")
                    endpoint_id = row["id"]
                    cur.execute("UPDATE night_ringers SET name=%s,trunk_id=%s,number=%s,destination=%s,ringtone=%s,active_schedule=%s,disabled=%s,ring_time_limit=%s WHERE id=%s",
                                (*params, endpoint_id))
                else:
                    cur.execute("INSERT INTO night_ringers (name,trunk_id,number,destination,ringtone,active_schedule,disabled,ring_time_limit) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)", params)
                    endpoint_id = cur.lastrowid
                trigger = f"nightringer:{endpoint_id}"
                if route_id:
                    cur.execute(f"SELECT id FROM `{SIP_DIALPLAN_TABLE}` WHERE id=%s AND `trigger`=%s", (route_id, trigger))
                    if not cur.fetchone():
                        route_id = None
                route_id = save_route(cur, partition, priority, name, number, None, trigger, None, key=route_id)
                cur.execute("UPDATE night_ringers SET extension_route_id=%s WHERE id=%s", (route_id, endpoint_id))

    def form(self, request, page, user, row=None, *, extension=False):
        from flask import jsonify
        from srv import plugin_sip
        from srv.web.night_ringer_schedule import schedule_editor
        from srv.web.pages.messages.form_common import _audio_picker_options

        if request.method in {"GET", "HEAD"} and "preview_ringtone" in request.args:
            return self.preview_ringtone(request.args["preview_ringtone"], user, extension=extension)

        if request.is_json and not extension:
            values = request.get_json(silent=True)
            if not isinstance(values, dict):
                return jsonify(ok=False, error="Invalid BLF check.")
            trunk = str(values.get("trunk_id") or "").strip()
            number = str(values.get("number") or "").strip()
            if not re.fullmatch(r"[0-9]{1,10}", trunk) or not night_ringer.NUMBER.fullmatch(number):
                return jsonify(ok=False, error="Choose a trunk and enter a valid BLF number.")
            token = os.environ.get(plugin_sip.TOKEN_ENV, "")
            if token:
                try:
                    with connect_endpoint_ipc(timeout=18) as connection:
                        connection.sendall(f"NIGHT_RINGER_BLF {token} {trunk} {number}\n".encode("ascii"))
                        return jsonify(json.loads(recv_line(connection)))
                except (OSError, ValueError):
                    pass
            return jsonify(ok=False, error="Error getting BLF status.")

        if request.args.get("sip_saved") == "1":
            return sip_endpoint_saved(request, page, user)
        trunks = {} if extension else {str(item["id"]): item["name"] for item in sip_trunk_output_choices()}
        partition_choices = {}
        if extension:
            ensure_siptrunks_schema()
            partition_choices = {str(item["id"]): item["name"] for item in partitions()}
        groups = sip_fetch_groups()
        group_ids = {str(item["id"]) for item in groups}
        ringtones = {key: f"Ringtone {key}" for key in night_ringer.TONES}
        ringtones.update({
            f'asset/{item["name"]}': f'Asset - {item["name"]}'
            for item in _audio_picker_options() if item.get("supported")
        })
        fields = ("name", "trunk_id", "number", "destination", "ringtone")
        saved = row or {"ringtone": "1"}
        disabled = request.form.get("disabled") == "1" if request.method == "POST" else bool(saved.get("disabled"))
        schedule = night_ringer_schedule.load(saved.get("active_schedule"))
        source = request.form if request.method == "POST" else saved
        values = {key: str(source.get(key, "")).strip() for key in fields}
        values["partition_id"] = str(source.get("partition_id") or 1)
        values["priority"] = str(source.get("priority") or 0)
        ring_limit = str(source.get("ring_time_limit") or "").strip()
        if extension:
            values["trunk_id"] = "0"
        destinations = (
            request.form.getlist("destination") if request.method == "POST"
            else recipient_group_ids(saved.get("destination"))
        )
        error = ""
        if request.method == "POST" and "night_ringer_schedule" in request.form:
            schedule["enabled"] = request.form.get("schedule_enabled") == "1"
            if schedule["enabled"]:
                try:
                    schedule = night_ringer_schedule.clean_schedule(request.form["night_ringer_schedule"], True)
                except ValueError as exc:
                    error = str(exc)
        if request.method == "POST" and not error:
            if not values["name"] or len(values["name"]) > 100:
                error = "Enter a name."
            elif extension and not re.fullmatch(r"[0-9*#]{1,100}", values["number"]):
                error = "Extension can only contain 0-9, *, and #."
            elif not extension and values["trunk_id"] not in trunks:
                error = "Choose a trunk."
            elif not night_ringer.NUMBER.fullmatch(values["number"]):
                error = "Enter a valid BLF number."
            elif not destinations or any(group not in group_ids for group in destinations):
                error = "Choose recipient groups."
            elif values["ringtone"] not in ringtones:
                error = "Choose a ringtone."
            elif ring_limit and (not re.fullmatch(r"[0-9]{1,10}", ring_limit) or int(ring_limit) > 4294967295):
                error = "Enter a valid ring time limit."
            else:
                night_ringer.ensure_schema()
                values["destination"] = "0" if "0" in destinations else sip_clean_groups(destinations)
                params = (*(values[key] for key in fields), json.dumps(schedule), int(disabled), int(ring_limit or 0) or None)
                if extension:
                    try:
                        self.save_extension(request, row, params)
                    except ValueError as exc:
                        error = str(exc)
                    except pymysql.err.IntegrityError as exc:
                        if exc.args[0] != 1062:
                            raise
                        error = "That extension is already in use in this partition."
                elif row:
                    sip_execute("UPDATE night_ringers SET name=%s,trunk_id=%s,number=%s,destination=%s,ringtone=%s,active_schedule=%s,disabled=%s,ring_time_limit=%s WHERE id=%s",
                                (*params, row["id"]))
                else:
                    sip_execute("INSERT INTO night_ringers (name,trunk_id,number,destination,ringtone,active_schedule,disabled,ring_time_limit) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)", params)
                if not error:
                    return sip_endpoint_saved(request, page, user)

        def options(field, choices):
            return "".join(
                f'<option value="{h(key)}"{" selected" if key == values[field] else ""}>{h(label)}</option>'
                for key, label in choices.items()
            )

        warning = f'<div class="error" role="alert">{h(error)}</div>' if error else ""
        if extension:
            trigger_fields = f"""
<label class="row">Extension<input class="control short-control" name="number" maxlength="100" pattern="[0-9*#]+" inputmode="tel" value="{h(values['number'])}" required></label>
<label class="row">Partition<select class="control" name="partition_id" required>{options("partition_id", partition_choices)}</select></label>
<label class="row">Priority<input class="control" name="priority" type="number" min="-2147483648" max="2147483647" value="{h(values['priority'])}" required></label>"""
        else:
            trigger_fields = f"""
<label class="row">Trunk<select class="control" name="trunk_id" required><option value="">Choose a trunk</option>{options("trunk_id", trunks)}</select></label>
<label class="row">BLF Number<input class="control short-control" name="number" maxlength="100" value="{h(values['number'])}" aria-describedby="blfStatus" required></label>
<div id="blfStatus" role="status" aria-live="polite" hidden></div>"""
        body = f"""<style>
.ringer-preview{{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:8px;align-items:center}}
#nightRingerForm .ringer-preview button{{display:grid;place-items:center;width:40px;height:40px;padding:0;background:transparent;color:inherit}}
#nightRingerForm .ringer-preview button:hover:not(:disabled){{background:rgba(127,127,127,.12)}}
#nightRingerForm .ringer-preview button:focus-visible{{outline-color:currentColor}}
#nightRingerForm .ringer-preview button:disabled{{opacity:.5}}
#nightRingerForm .input-group-picker summary span{{flex:1;min-width:0;line-height:1.25;overflow-wrap:anywhere}}
#nightRingerForm .input-group-picker summary::after{{flex:none}}
</style>
<form method="post" class="grid form-surface" id="nightRingerForm">
{warning}
<label class="row">Name<input class="control" name="name" maxlength="100" value="{h(values['name'])}" required></label>
{trigger_fields}
<div class="row">
<label>Recipients</label>
{sound_input_group_dropdown(groups, "destination", destinations)}
</div>
<div class="row">
<label for="nightRingerTone">Ringtone</label>
<div class="ringer-preview">
<select class="control" name="ringtone" id="nightRingerTone" required><option value="" disabled{" selected" if values["ringtone"] not in ringtones else ""}>Choose a ringtone</option>{options("ringtone", ringtones)}</select>
<button type="button" id="playNightRinger" aria-label="Play ringtone" title="Play ringtone"><i class="fa-solid fa-play fa-fw" aria-hidden="true"></i></button>
</div>
<div id="ringtonePreviewStatus" class="notice" role="status" hidden></div>
</div>
<label class="row">Ring time limit (seconds)<input class="control short-control" name="ring_time_limit" type="number" min="0" max="4294967295" placeholder="No limit" value="{h(ring_limit)}"></label>
{schedule_editor(schedule)}
{choice("disabled", 1, "Disabled", disabled)}
<button class="button" type="submit">Save</button>
</form>"""
        script = r"""<script>
(() => {
  const form = document.getElementById('nightRingerForm');
  const number = form.elements.number;
  const trunk = form.elements.trunk_id;
  const status = document.getElementById('blfStatus');
  const groups = form.querySelector('.input-group-picker');
  if (groups) {
    const summary = groups.querySelector('summary');
    const groupNames = document.createElement('span');
    summary.replaceChildren(groupNames);
    const all = groups.querySelector('input[value="0"]');
    function updateGroupSummary() {
      const names = Array.from(groups.querySelectorAll('input:checked'), input =>
        input.closest('label').querySelector('.md-checkbox-text').textContent
      );
      groupNames.textContent = names.length ? names.join(', ') : 'Select recipient groups';
      const lineHeight = parseFloat(getComputedStyle(groupNames).lineHeight);
      if (groupNames.scrollHeight > lineHeight * 2 + 1) {
        groupNames.textContent = names.length + (names.length === 1 ? ' group selected' : ' groups selected');
      }
    }
    function updateGroups() {
      groups.querySelectorAll('input').forEach(input => {
        input.disabled = Boolean(all?.checked && input !== all);
        if (input.disabled) input.checked = false;
      });
      updateGroupSummary();
    }
    groups.addEventListener('change', updateGroups);
    window.addEventListener('resize', updateGroupSummary);
    document.fonts.ready.then(updateGroupSummary);
    document.addEventListener('click', event => {
      if (!groups.contains(event.target)) groups.open = false;
    });
    groups.addEventListener('keydown', event => {
      if (event.key === 'Escape' && groups.open) {
        event.preventDefault();
        groups.open = false;
        summary.focus();
      }
    });
    updateGroups();
  }
  const ringtone = form.elements.ringtone;
  const play = document.getElementById('playNightRinger');
  const icon = play.querySelector('i');
  const previewStatus = document.getElementById('ringtonePreviewStatus');
  let preview;
  function updatePreviewButton(playing) {
    icon.classList.toggle('fa-play', !playing);
    icon.classList.toggle('fa-stop', playing);
    const label = playing ? 'Stop ringtone' : 'Play ringtone';
    play.setAttribute('aria-label', label);
    play.title = label;
  }
  function stopPreview() {
    const audio = preview;
    preview = null;
    audio?.pause();
    updatePreviewButton(false);
    play.disabled = !ringtone.value;
    previewStatus.hidden = true;
  }
  play.addEventListener('click', () => {
    if (preview) {
      stopPreview();
      return;
    }
    const url = new URL(window.location.href);
    url.searchParams.set('preview_ringtone', ringtone.value);
    const audio = new Audio(url.href);
    audio.loop = true;
    preview = audio;
    updatePreviewButton(true);
    previewStatus.hidden = true;
    function failed() {
      if (preview !== audio) return;
      stopPreview();
      previewStatus.textContent = 'Could not play the ringtone.';
      previewStatus.hidden = false;
    }
    audio.addEventListener('error', failed);
    audio.play().catch(failed);
  });
  ringtone.addEventListener('change', stopPreview);
  stopPreview();
  if (!trunk) return;
  let timer, check;
  function show(text, warning = false) {
    status.textContent = text;
    status.className = warning ? 'notice' : '';
    status.hidden = !text;
  }
  function update() {
    clearTimeout(timer);
    check?.abort();
    const value = number.value.trim();
    if (!value || !trunk.value) {
      show('');
      return;
    }
    const controller = new AbortController();
    check = controller;
    show('Checking BLF…');
    timer = setTimeout(async () => {
      try {
        const response = await fetch(window.location.href, {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({trunk_id: trunk.value, number: value}),
          signal: controller.signal
        });
        const result = await response.json();
        if (!controller.signal.aborted) show(result.ok ? result.status : result.error, !result.ok);
      } catch (error) {
        if (error.name !== 'AbortError') show('Error getting BLF status.', true);
      }
    }, 450);
  }
  number.addEventListener('input', update);
  trunk.addEventListener('change', update);
  update();
})();
</script>"""
        return page(night_ringer.NAME, sip_form_frame(body + script), "endpoints", user)

    def preview_ringtone(self, ringtone, user, *, extension=False):
        from flask import abort, send_file
        from srv.web.app import user_can_access_asset
        from srv.web.pages.assets.index import asset_kind, asset_mime, read_sample

        if ringtone in night_ringer.TONES:
            audio = io.BytesIO()
            with wave.open(audio, "wb") as wav:
                wav.setparams((ENDPOINT_PCM_CHANNELS, 2, ENDPOINT_PCM_SAMPLE_RATE, 0, "NONE", "not compressed"))
                cadence = night_ringer.US_CADENCE if extension else None
                wav.writeframes(b"".join(night_ringer.tone_frames(ringtone, cadence)))
            audio.seek(0)
            return send_file(audio, mimetype="audio/wav")

        if not ringtone.startswith("asset/"):
            abort(404)
        try:
            path = night_ringer.ringtone_asset_path(ringtone)
            if not user_can_access_asset(user, path.name):
                abort(404)
            if asset_kind(path, path.name) == "audio":
                return send_file(path, mimetype=asset_mime("audio", path.name))
            if path.suffix.lower() == ".ogg" and read_sample(path, 4) == b"OggS":
                return send_file(path, mimetype="audio/ogg")
        except (OSError, ValueError):
            abort(404)
        abort(415)


def registered_speaker_names():
    from sip.index import sip_server
    with sip_server.lock:
        now = time.time()
        return {name for name in sip_server.registration_peers if sip_server.registrations.get(name, 0) > now}


def sip_directory_status(module):
    ensure_siptrunks_schema()
    output = module in DEVICE_MODULES
    items = []

    def add(row, kind, label, address, **details):
        broadcast = output and broadcast_device(row)
        items.append(dict(id=f"{kind}-{row['id']}", name=row["name"] or row.get("extension", ""), address=address, model="",
                          type=label, direction="Input+Output" if broadcast else "Input", output_capable=broadcast,
                          bell_capable=broadcast, capabilities=["management", "sip"], **details))

    if output:
        rows = speakers()
        templates = provisioning.templates() if any(row.get("prov_template") for row in rows) else {}
        registered = registered_speaker_names()
        parent_templates = {device["id"]: device.get("prov_template") for device in rows}
        registered_parents = {row["prov_parent"] for row in rows if row["prov_parent"] and row["username"] in registered}
        for row in rows:
            if DEVICE_MODULE[row["device_kind"]] != module:
                continue
            available = row["id"] in registered_parents if row["prov_port"] == 0 else row["username"] in registered
            status = siptrunks_status_label(row) if available else "Offline"
            if available and not status.lower().startswith("online"):
                status = "Online"
            provider = row.get("prov_template") or parent_templates.get(row.get("prov_parent"))
            add(row, "speaker", templates.get(provider, {}).get("label", DEVICE_LABEL[row["device_kind"]]), row.get("extension") or "",
                available=available, status=status, status_state="online" if available else "offline",
                managed_by=f"speaker-{row['prov_parent']}" if row.get("prov_parent") else None)
    else:
        for row in sip_query_all(f"SELECT id,name FROM `{transparent.PROFILE_TABLE}` ORDER BY name"):
            add(row, "transparent", transparent.LABEL, "")
        partition_rows = partitions()
        partition_names = {str(p["id"]):p["name"] for p in partition_rows}
        for row in sip_query_all("SELECT r.*,t.name AS trunk FROM sip_outbound_routes r JOIN `sip-trunks` t ON t.id=r.trunk_id ORDER BY r.priority DESC,r.name"):
            names = ", ".join(partition_names.get(key, key) for key in row["partition_ids"].split(","))
            add(row, "route", "Outbound Route", f"{row['patterns']} → {row['trunk']} · {names} · Priority {row['priority']}")
        for row in partition_rows:
            read_only = freepbx.enabled() and row["name"].casefold() == freepbx.PARTITION.casefold()
            add(row, "partition", "Partition", "", read_only=read_only)
        for row in sip_query_all(
            f"SELECT d.*, (SELECT GROUP_CONCAT(p.name ORDER BY p.name SEPARATOR ', ') "
            f"FROM `{SIP_DIALPLAN_TABLE}` a JOIN sip_partitions p ON p.id=a.partition_id "
            "WHERE a.id=d.id OR (a.parent_id=d.id AND a.extension=d.extension)) AS partition_name "
            f"FROM `{SIP_DIALPLAN_TABLE}` d WHERE d.parent_id IS NULL AND d.`trigger` NOT LIKE 'nightringer:%%' ORDER BY extension,priority DESC"
        ):
            add(row, "dialplan", "Extension", f"{row['extension']} - {row['partition_name']} - Priority {row['priority']}")
        for row in sip_query_all(
            f"SELECT MIN(d.id) AS id,d.name,d.extension,d.priority,GROUP_CONCAT(p.name ORDER BY p.name SEPARATOR ', ') AS partition_name "
            f"FROM `{SIP_DIALPLAN_TABLE}` d JOIN `{SIP_DIALPLAN_TABLE}` primary_route ON primary_route.id=d.parent_id "
            "JOIN sip_partitions p ON p.id=d.partition_id WHERE primary_route.speaker_id IS NOT NULL AND d.extension<>primary_route.extension "
            "GROUP BY d.parent_id,d.extension,d.priority,d.name"
        ):
            add(row, "dialplan", "Alternate Extension", f"{row['extension']} - {row['partition_name']} - Priority {row['priority']}")
    name = SIP_MODULES[module]
    return dict(module=module, display_name=name, name=name, system_builtin=True, enabled=True, loaded=True,
                trusted=True, can_load=True, input_capable=True, output_capable=output, endpoints=items)


class ProvisionedAudioSession:
    mode = SIP_OUTPUT_MODE_PAGE

    def __init__(self, provider, destinations, state, public_audio):
        self.provider = provider
        self.destinations = destinations
        self.state = state
        self.public_audio = public_audio
        self.ready_sent = False
        self.stopped = threading.Event()
        self.close = None
        self.lock = threading.Lock()

    def start(self):
        try:
            with self.lock:
                if self.stopped.is_set():
                    return
                self.send, self.close = self.provider.start_provisioned_audio(
                    self.state.module_name, self.state.stream_id, self.destinations, self.state.metadata)
                self.ready_sent = True
            self.state.session_ready(self)
            if self.public_audio:
                threading.Thread(target=self.play, daemon=True).start()
        except Exception as exc:
            log(f"Provisioned audio start failed: {exc}")
            self.stop()

    def play(self):
        deadline = time.monotonic()
        try:
            for frame in endpoint_pcm_audio_frames(self.public_audio):
                if self.stopped.wait(max(0, deadline-time.monotonic())):
                    break
                self.send(frame)
                deadline += .02
        finally:
            self.stop()

    def receive_audio(self, frame):
        if self.ready_sent and not self.public_audio and not self.stopped.is_set():
            self.send(frame)

    def finish_input_stream(self):
        if not self.public_audio:
            self.stop()

    def stop(self):
        with self.lock:
            if self.stopped.is_set():
                return
            self.stopped.set()
        try:
            if self.close:
                self.close()
        finally:
            self.state.session_done(self)


def dispatch_sip_simple(row, metadata):
    from broadcasts import expand_broadcast_record_variables
    from sip.index import sip_server

    if "freepbx_contacts" in row:
        dispatch_freepbx_visual(row, metadata, sip_server)
        return
    try:
        template = row["simple_template"] if row["simple_template"] is not None else "{longmessage}"
        fields = "|".join(SIP_SIMPLE_FIELDS)
        template = re.sub(rf"(?<!\$)\{{({fields})\}}", r"$\g<0>", template, flags=re.IGNORECASE)
        record = {key: metadata.get(key) for key in ("sender", "issued", "groups")}
        record["longmessage"] = template
        conn = get_dict_db_connection()
        try:
            with conn.cursor() as cur:
                expand_broadcast_record_variables(
                    cur, record, extra_vars={key: metadata.get(key) for key in SIP_SIMPLE_FIELDS},
                )
        finally:
            conn.close()
        message = record["longmessage"]
        markdown = bool(row.get("simple_markdown"))
        multiline = bool(row.get("simple_multiline"))
        if not markdown:
            message = filter_message_markdown(message, list_style="bullet" if multiline else "comma")
        if not multiline:
            message = " ".join(line.strip() for line in message.splitlines() if line.strip())
        sip_server.send_outbound_message(row["trunk_id"], row["number"], message, markdown=markdown)
    except Exception as exc:
        log(f"SIP SIMPLE delivery failed for endpoint {row['id']}: {exc}")


def dispatch_freepbx_visual(row, metadata, server):
    from srv import ua_visual

    short, long = (filter_message_markdown(str(metadata.get(field) or "")) for field in ("shortmessage", "longmessage"))
    body = ua_visual.simple_text(short, long)
    sender = str(metadata.get("sender") or "").strip()
    title = str(metadata.get("name") or sender).strip()
    image_name = str(metadata.get("image") or "").strip()
    image = None
    if image_name and Path(image_name).name == image_name and not any(char in image_name for char in "/\\:"):
        asset = Path(os.getenv("ASSET_PATH", "/var/lib/openpagingserver/assets")).resolve()
        candidate = (asset / image_name).resolve()
        if candidate.parent == asset and candidate.is_file():
            image = candidate
    with loaded_modules_lock:
        modules = tuple(loaded_modules.values())

    def send_contact(contact):
        try:
            instruction = ua_visual.ua_visual_instruct(modules, contact.get("ua"))
            if instruction:
                remote, _, _ = server.parse_sip_target(contact["uri"])
                local = server.local_ip_for(remote)
                local = f"[{local}]" if ":" in local else local
                xml = ua_visual.popup(instruction, f"http://{local}:{freepbx.web_port}", title, body, image)
                server.send_contact_visual(contact, xml, sender=sender, event=instruction["event"])
                return True
        except (OSError, ValueError, RuntimeError):
            pass
        if not body:
            return True
        try:
            server.send_contact_visual(contact, body, sender=sender)
            return True
        except (OSError, ValueError, RuntimeError):
            return False

    contacts = {contact["uri"]: contact for contact in row["freepbx_contacts"]}
    if not contacts:
        return
    with ThreadPoolExecutor(max_workers=min(8, len(contacts))) as workers:
        delivered = list(workers.map(send_contact, contacts.values()))
    if body and not any(delivered):
        try:
            server.send_outbound_message(row["trunk_id"], row["number"], body, sender=sender)
        except (OSError, ValueError, RuntimeError) as exc:
            log(f"FreePBX visual delivery failed for {row['id']}: {type(exc).__name__}")


class BuiltinSipTrunksRuntime:
    module = "siptrunks"

    def __init__(self):
        self.lock = threading.Lock()
        self.streams = {}

    def get_endpoint_status(self):
        return get_siptrunks_endpoint_status()

    def resolve_output_rows(self, sub_targets):
        rows = sip_fetch_output_rows()
        if any(str(target).strip().lower() == "all" for target in sub_targets):
            return rows
        wanted = {str(target).strip() for target in sub_targets if str(target).strip()}
        matched = []
        for row in rows:
            row_id = str(row.get("id") or "").strip()
            kind = "simple" if row.get("mode") == SIP_OUTPUT_MODE_SIMPLE else "number"
            if f"{kind}-{row_id}" not in wanted and row_id not in wanted:
                continue
            canonical = sip_fetch_output_row(row_id) if row_id.isdigit() else None
            matched.append(canonical or row)
        return matched

    def handle_dispatch(self, action, stream_id, msg_id, sub_targets, metadata=None):
        if action not in {"prepare_audio", "prepare_livepage", "sendmsg"}:
            mark_ready(self.module, stream_id)
            return
        rows = self.resolve_output_rows(sub_targets)
        simple_rows = [row for row in rows if row.get("mode") == SIP_OUTPUT_MODE_SIMPLE]
        rows = [row for row in rows if row.get("mode") != SIP_OUTPUT_MODE_SIMPLE]
        if simple_rows and action in {"sendmsg", "prepare_audio"}:
            payload = metadata or {}
            if msg_id and "type" not in payload:
                payload = {**(fetch_broadcast(msg_id) or {}), **payload}
            public = public_message_values(payload.get("public_message")) or {}
            public_payload = {**payload, **{key: value for key, value in public.items() if value.strip()}}
            sending_simple = False
            for row in simple_rows:
                message_payload = public_payload if row.get("message_audience") == "public" else payload
                if any(str(message_payload.get(key) or "").strip() for key in ("shortmessage", "longmessage", "image")):
                    threading.Thread(target=dispatch_sip_simple, args=(row, message_payload), daemon=True).start()
                    sending_simple = True
            if sending_simple and not rows and action == "prepare_audio":
                mark_ready(self.module, stream_id)
                return
        if action == "sendmsg":
            public = public_message_values((metadata or {}).get("public_message")) or {}
            if not public.get("audio"):
                return
            rows = [row for row in rows if row.get("message_audience") == "public"]
        groups = {}
        if self.module in DEVICE_MODULES and any(row.get("prov_audio") for row in rows):
            from sip.index import sip_server
            with sip_server.lock:
                peers = {user: route.get("host") for user, (route, _) in sip_server.registration_peers.items()
                         if sip_server.registrations.get(user, 0) > time.time()}
            with loaded_modules_lock:
                modules = dict(loaded_modules)
            rows, groups = provisioning.audio_groups(rows, modules, peers)
        if (not rows and not groups) or any(not str(row.get("trunk_id") or "").strip() for row in rows):
            if action != "sendmsg":
                mark_failed(self.module, stream_id)
            return
        state = SipTrunksStreamState(self.module, stream_id, metadata or {}, self.remove_stream)
        with self.lock:
            self.streams[stream_id] = state
        for provider, destinations in groups.items():
            public = public_message_values((metadata or {}).get("public_message")) or {}
            state.add_session(ProvisionedAudioSession(modules[provider], destinations, state, public.get("audio")))
        for row in rows:
            session = SipOutputSession(
                row,
                metadata or {},
                state.recorder,
                state.session_ready,
                state.session_done,
                module_name=self.module,
                stream_id=stream_id,
            )
            state.add_session(session)
        sessions = list(state.sessions)
        for session in sessions:
            session.start()
        if action == "sendmsg":
            state.finish_input()
        state.mark_nonblocking_ready()

    def receive_audio(self, chunk, stream_id):
        with self.lock:
            state = self.streams.get(stream_id)
        if state is not None:
            state.receive_audio(chunk)

    def end_stream(self, stream_id, stopped=False):
        with self.lock:
            state = self.streams.get(stream_id)
        if state is not None:
            if stopped:
                state.stop_all()
            else:
                state.finish_input()

    def remove_stream(self, stream_id):
        with self.lock:
            self.streams.pop(stream_id, None)

    def shutdown(self):
        with self.lock:
            states = list(self.streams.values())
            self.streams.clear()
        for state in states:
            state.stop_all()


class FreePBXWeb(BuiltinSipTrunksWeb):
    freepbx_destination = True
    vendor_module = freepbx.MODULE

    def forms(self):
        return {"number": {"label": freepbx.DESTINATION_LABEL, "description": freepbx.DESTINATION_DESCRIPTION}}


def freepbx_destination_rows():
    return sip_query_all(
        f"SELECT * FROM `{SIP_OUTPUT_TABLE}` WHERE trunk_id=%s ORDER BY name,id",
        (freepbx.DESTINATION_TRUNK_ID,),
    )


class FreePBXRuntime(BuiltinSipTrunksRuntime):
    module = freepbx.MODULE

    @staticmethod
    def trunk_online():
        from sip.index import sip_server

        trunk = freepbx.virtual_trunk()
        return bool(trunk and sip_server.registrations.get(trunk["username"], 0) > time.time())

    def get_endpoint_status(self):
        online = self.trunk_online()
        extensions = []
        current = freepbx.inventory_current()
        for key, row in sorted(freepbx.inventory.items()):
            reachable = online and current and row.get("online")
            status = ("Online" if reachable else "Offline") if key.startswith("ext-") else ""
            extensions.append(dict(id=key, name=row["name"], address=row["address"], type=row["type"],
                                   direction="Output", output_capable=True, bell_capable=True, read_only=True,
                                   status=status, status_state=status.lower()))

        return dict(
            module=self.module, name="FreePBX", display_name="FreePBX",
            system_builtin=True, enabled=True, loaded=True, can_load=True, trusted=True,
            input_capable=False, output_capable=True,
            description="Extensions and page groups synchronized from FreePBX.",
            endpoints=extensions + [
                dict(id=f"number-{row['id']}", name=row["name"], address=row["number"], type="Custom Destination",
                     direction="Output", output_capable=True, bell_capable=True,
                     status="" if online else "Offline", status_state="" if online else "offline")
                for row in freepbx_destination_rows()
            ],
        )

    def resolve_output_rows(self, sub_targets):
        from sip.intercom import speaker_headers

        if not self.trunk_online():
            return []
        targets = {str(target).strip().lower() for target in sub_targets}
        rows = []
        inventory = freepbx.inventory
        current = freepbx.inventory_current()
        visual_targets = {}
        for key, endpoint in inventory.items():
            if "all" not in targets and key not in targets:
                continue
            if not current or (key.startswith("ext-") and not endpoint.get("online")):
                continue
            members = [key] if key.startswith("ext-") else [f"ext-{member}" for member in endpoint.get("members", ())]
            if members and not any(inventory.get(member, {}).get("online") for member in members):
                continue
            row = {
                "id": key, "number": key.replace("*", "s").replace("#", "h"),
                "trunk_id": freepbx.TRUNK, "mode": SIP_OUTPUT_MODE_PAGE,
                "headers_json": speaker_headers("combined", False),
            }
            rows.append(row)
            for member in members:
                device = inventory.get(member)
                if device and device["message"] and device.get("online") and device.get("contacts"):
                    visual_targets[member] = device["contacts"]
        for key, contacts in visual_targets.items():
            rows.append({"id": key, "number": key, "trunk_id": freepbx.TRUNK,
                         "mode": SIP_OUTPUT_MODE_SIMPLE, "freepbx_contacts": contacts})
        for row in freepbx_destination_rows():
            key = f"number-{row['id']}"
            if ("all" in targets or key in targets) and freepbx.DESTINATION_NUMBER.fullmatch(row["number"]):
                number = row["number"].translate(str.maketrans("+*#", "psh"))
                rows.append({**row, "id": key, "number": f"dest-{number}", "trunk_id": freepbx.TRUNK,
                             "freepbx_destination": True})
        return rows


class SpeakerRuntime(BuiltinSipTrunksRuntime):
    def __init__(self, module="sipspeakers"):
        super().__init__()
        self.module = module

    def get_endpoint_status(self):
        return sip_directory_status(self.module)

    def handle_dispatch(self, action, stream_id, msg_id, sub_targets, metadata=None):
        if action in ("sendmsg", "prepare_audio") and msg_id:
            threading.Thread(target=self.dispatch_provisioned, args=(stream_id, msg_id, sub_targets, metadata),
                             daemon=True).start()
        super().handle_dispatch(action, stream_id, msg_id, sub_targets, metadata)

    def dispatch_provisioned(self, stream_id, msg_id, sub_targets, metadata):
        from sip.index import sip_server
        rows = [row for row in self.resolve_output_rows(sub_targets) if row.get("prov_template")]
        if not rows:
            return
        templates = provisioning.templates()
        targets = {}
        ids = tuple(row["id"] for row in rows)
        records = sip_query_all("SELECT id,prov_template,prov_push AS push_secret,prov_config,prov_mac "
                                "FROM `sip-trunks` WHERE id IN %s", (ids,))
        details = {(record["id"],record["prov_template"]):record for record in records}
        for row in rows:
            template = templates.get(row["prov_template"])
            if not template or not template.get("broadcast"):
                continue
            with sip_server.lock:
                address = sip_server.registration_peers.get(row["username"], ({},))[0].get("host")
            if not address:
                continue
            record = details.get((row["id"],row["prov_template"]))
            if record:
                device = template["broadcast"]({**row, **record}, address)
                if device:
                    targets.setdefault(template["module"], []).append(device)
        for module, devices in targets.items():
            dispatch_to_module(module, "provisioned_push", stream_id, msg_id, ["provisioned"],
                               {**(metadata or {}), "provisioned_devices": devices})

    def resolve_output_rows(self, sub_targets):
        wanted = set(map(str, sub_targets))
        registered = registered_speaker_names()
        return [dict(row, trunk_id=row["id"], number=row["username"], mode="page", message_audience="public")
                for row in speakers() if DEVICE_MODULE[row["device_kind"]] == self.module and broadcast_device(row) and row["username"] in registered
                and ("all" in wanted or f"speaker-{row['id']}" in wanted or str(row["id"]) in wanted)]


MULTICAST_RTP_FORM_SCRIPT = r"""<script>
(function() {
  function escapeAttr(value) {
    return String(value == null ? '' : value).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }
  function escapeHtml(value) {
    return String(value == null ? '' : value).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }
  function isIpv4MulticastHost(host) {
    var parts = String(host || '').trim().split('.');
    if (parts.length !== 4) return false;
    var first = Number(parts[0]);
    return Number.isInteger(first) && first >= 224 && first <= 239;
  }
  function isMulticastHost(host) {
    host = String(host || '').trim().toLowerCase().replace(/^\[|\]$/g, '');
    if (host.indexOf(':') >= 0) return host.indexOf('ff') === 0;
    return isIpv4MulticastHost(host);
  }
  function parseRtp(url) {
    var m = /^rtp:\/\/(.+)$/i.exec(String(url || '').trim());
    if (!m) return null;
    var rest = m[1].split('/')[0];
    var host, port;
    if (rest.charAt(0) === '[') {
      var idx = rest.indexOf(']');
      host = rest.slice(1, idx);
      port = rest.slice(idx + 2);
    } else {
      var bits = rest.split(':');
      host = bits[0];
      port = bits[1];
    }
    return { host: host, port: Number(port) };
  }
  function looksLikeSource(url) {
    var u = String(url || '').trim().toLowerCase();
    return u.indexOf('http://') === 0 || u.indexOf('https://') === 0 || u.indexOf('rtp://') === 0;
  }
  function warnFor(url) {
    var rtp = parseRtp(url);
    if (!rtp || !rtp.port) return '';
    if (isMulticastHost(rtp.host)) return '';
    if (STANDBY_PORT_CONFLICTS.indexOf(rtp.port) >= 0) return 'Port ' + rtp.port + ' is already in use';
    return '';
  }
  var DRAG = '\u2630', UP = '\u25B4', DOWN = '\u25BE', TRASH = '\uD83D\uDDD1', WARN = '\u26A0';

  function setupStreamList(listId, hiddenId) {
    var listEl = document.getElementById(listId);
    var hiddenEl = document.getElementById(hiddenId);
    if (!listEl || !hiddenEl) return null;
    var items;
    try { items = JSON.parse(hiddenEl.value || '[]'); } catch (e) { items = []; }
    if (!Array.isArray(items)) items = [];
    items = items.map(function(x) {
      if (typeof x === 'string') return {kind: 'network', address: x};
      if (x && String(x.kind || 'network').toLowerCase() === 'linein') return {kind: 'linein', input_id: String(x.input_id || ''), device_id: String(x.device_id || ''), fallback: x.fallback || 'unplugged', silence_seconds: x.silence_seconds == null ? 30 : x.silence_seconds};
      return {kind: 'network', address: x && (x.address || x.url) || ''};
    });
    if (items.length === 0) items = [{kind: 'network', address: ''}];
    var dragIndex = null;

    function sync() {
      var rows = listEl.querySelectorAll('.stream-row');
      if (rows.length) {
        items = Array.prototype.map.call(rows, function(row) {
          var kind = row.querySelector('.source-kind').value;
          if (kind === 'linein') {
            var input = row.querySelector('.source-linein');
            var fallback = row.querySelector('.source-fallback');
            var silence = row.querySelector('.source-silence');
            return {kind: 'linein', input_id: input.value, device_id: input.options[input.selectedIndex].getAttribute('data-device') || '', fallback: fallback.value, silence_seconds: silence.value || 30};
          }
          return {kind: 'network', address: row.querySelector('.stream-url').value};
        });
      }
      hiddenEl.value = JSON.stringify(items.filter(function(item) { return item.kind === 'linein' || !!String(item.address || '').trim(); }));
    }
    function rowHtml(item, i) {
      var isLineIn = item.kind === 'linein';
      var warn = isLineIn ? '' : warnFor(item.address);
      var inputOptions = '<option value="" disabled' + (!item.input_id ? ' selected' : '') + '>Select Line-in</option>' + LINEIN_ENDPOINTS.map(function(source) { return '<option value="' + escapeAttr(source.id) + '" data-device="' + escapeAttr(source.device_id || '') + '"' + (String(source.id) === String(item.input_id) ? ' selected' : '') + '>' + escapeHtml(source.name) + '</option>'; }).join('');
      return '<div class="stream-row" data-idx="' + i + '">' +
        '<span class="drag-handle" draggable="true" data-idx="' + i + '" title="Drag to reorder">' + DRAG + '</span>' +
        '<select class="control source-kind" data-idx="' + i + '"><option value="network"' + (!isLineIn ? ' selected' : '') + '>Network</option><option value="linein"' + (isLineIn ? ' selected' : '') + '>Line-in</option></select>' +
        '<input class="control stream-url" data-idx="' + i + '" value="' + escapeAttr(item.address || '') + '" placeholder="' + escapeAttr(STANDBY_PLACEHOLDER) + '"' + (isLineIn ? ' style="display:none"' : '') + '>' +
        '<select class="control source-linein" data-idx="' + i + '"' + (!isLineIn ? ' style="display:none"' : ' required') + '>' + inputOptions + '</select>' +
        '<select class="control source-fallback" data-idx="' + i + '"' + (!isLineIn ? ' style="display:none"' : '') + '><option value="unplugged"' + (item.fallback !== 'silence' ? ' selected' : '') + '>Use next on unplugged</option><option value="silence"' + (item.fallback === 'silence' ? ' selected' : '') + '>Use next on silence</option></select>' +
        '<input class="control source-silence" data-idx="' + i + '" type="number" min="1" max="86400" value="' + escapeAttr(item.silence_seconds || 30) + '" placeholder="Minimum silence threshold (seconds)" title="Minimum silence threshold (seconds)"' + (!isLineIn || item.fallback !== 'silence' ? ' style="display:none"' : '') + '>' +
        '<span class="stream-warn' + (warn ? ' show' : '') + '">' + WARN + ' <span class="warn-text">' + escapeHtml(warn) + '</span></span>' +
        '<button type="button" class="icon-btn" data-act="add" data-idx="' + i + '" title="Add stream">+</button>' +
        '<button type="button" class="icon-btn" data-act="up" data-idx="' + i + '"' + (i === 0 ? ' disabled' : '') + ' title="Move up">' + UP + '</button>' +
        '<button type="button" class="icon-btn" data-act="down" data-idx="' + i + '"' + (i === items.length - 1 ? ' disabled' : '') + ' title="Move down">' + DOWN + '</button>' +
        '<button type="button" class="icon-btn trash" data-act="remove" data-idx="' + i + '" title="Remove">' + TRASH + '</button>' +
        '</div>';
    }
    function render() {
      var html = '';
      for (var i = 0; i < items.length; i++) html += rowHtml(items[i], i);
      listEl.innerHTML = html;
      sync();
    }
    listEl.addEventListener('click', function(event) {
      var btn = event.target.closest('.icon-btn');
      if (!btn) return;
      var idx = Number(btn.getAttribute('data-idx'));
      var act = btn.getAttribute('data-act');
      if (act === 'add') {
        if (items.length >= STANDBY_MAX_SOURCES) return;
        items.splice(idx + 1, 0, {kind: 'network', address: ''});
      } else if (act === 'remove') {
        items.splice(idx, 1);
        if (items.length === 0) items = [''];
      } else if (act === 'up' && idx > 0) {
        var a = items[idx]; items[idx] = items[idx - 1]; items[idx - 1] = a;
      } else if (act === 'down' && idx < items.length - 1) {
        var b = items[idx]; items[idx] = items[idx + 1]; items[idx + 1] = b;
      } else { return; }
      render();
    });
    listEl.addEventListener('input', function(event) {
      var idx = Number(event.target.getAttribute('data-idx'));
      if (event.target.classList.contains('stream-url')) items[idx].address = event.target.value;
      if (event.target.classList.contains('source-silence')) items[idx].silence_seconds = event.target.value;
      sync();
      var row = event.target.closest('.stream-row');
      var warnEl = row ? row.querySelector('.stream-warn') : null;
      if (warnEl) {
        var warn = items[idx].kind === 'linein' ? '' : warnFor(items[idx].address);
        warnEl.classList.toggle('show', !!warn);
        var wt = warnEl.querySelector('.warn-text');
        if (wt) wt.textContent = warn;
      }
    });
    listEl.addEventListener('change', function(event) {
      var idx = Number(event.target.getAttribute('data-idx'));
      if (event.target.classList.contains('source-kind')) items[idx] = event.target.value === 'linein' ? {kind: 'linein', input_id: '', device_id: '', fallback: 'unplugged', silence_seconds: 30} : {kind: 'network', address: ''};
      if (event.target.classList.contains('source-linein')) { items[idx].input_id = event.target.value; items[idx].device_id = event.target.options[event.target.selectedIndex].getAttribute('data-device') || ''; }
      if (event.target.classList.contains('source-fallback')) items[idx].fallback = event.target.value;
      render();
    });
    listEl.addEventListener('dragstart', function(event) {
      var handle = event.target.closest('.drag-handle');
      if (!handle) { event.preventDefault(); return; }
      dragIndex = Number(handle.getAttribute('data-idx'));
      event.dataTransfer.effectAllowed = 'move';
      try { event.dataTransfer.setData('text/plain', String(dragIndex)); } catch (e) {}
      var row = handle.closest('.stream-row');
      if (row) row.classList.add('dragging');
    });
    listEl.addEventListener('dragover', function(event) { event.preventDefault(); });
    listEl.addEventListener('drop', function(event) {
      event.preventDefault();
      var row = event.target.closest('.stream-row');
      if (row == null || dragIndex == null) { dragIndex = null; return; }
      var target = Number(row.getAttribute('data-idx'));
      if (target === dragIndex) { dragIndex = null; render(); return; }
      var moved = items.splice(dragIndex, 1)[0];
      items.splice(target, 0, moved);
      dragIndex = null;
      render();
    });
    listEl.addEventListener('dragend', function() { dragIndex = null; render(); });
    render();
    return {
      count: function() { sync(); return items.filter(function(item) { return item.kind === 'linein' ? !!item.input_id : !!String(item.address || '').trim(); }).length; },
      invalid: function() { sync(); return items.some(function(item) { return item.kind === 'linein' ? (!item.input_id || !LINEIN_ENDPOINTS.some(function(source) { return String(source.id) === String(item.input_id); })) : (!!String(item.address || '').trim() && !looksLikeSource(item.address)); }); },
    };
  }

  var multicastForm = document.getElementById('multicastRtpForm');
  var multicastAddress = document.getElementById('multicastAddress');
  var multicastPort = document.getElementById('multicastPort');
  var packetMs = document.getElementById('packetMs');
  var saveMulticastRtp = document.getElementById('saveMulticastRtp');
  var multicastClientError = document.getElementById('multicastClientError');
  var standbyModeRadios = document.getElementsByName('standby_mode');
  function getStandbyMode() {
    for (var i = 0; i < standbyModeRadios.length; i++) {
      if (standbyModeRadios[i].checked) return standbyModeRadios[i].value;
    }
    return 'stop';
  }
  var standbyRebroadcast = document.getElementById('standbyRebroadcast');
  var standbyEmergency = document.getElementById('standbyEmergency');
  var standbyMsgAction = document.getElementById('standbyMsgAction');
  var standbyMsgPriority = document.getElementById('standbyMsgPriority');
  var standbyKeepText = document.getElementById('standbyKeepText');
  var standbyThresholdText = document.getElementById('standbyThresholdText');
  var standbyOrHigher = document.getElementById('standbyOrHigher');
  var mutePriority = document.getElementById('mutePriority');
  var mutePriorityOrHigher = document.getElementById('mutePriorityOrHigher');
  var multicastCodec = document.getElementById('multicastCodec');
  var multicastPayloadType = document.getElementById('multicastPayloadType');
  var codecChangeWarn = document.getElementById('codecChangeWarn');
  var codecHdInfo = document.getElementById('codecHdInfo');
  var codecHdInfoText = document.getElementById('codecHdInfoText');

  function selectedCodecMaxPacketMs() {
    var codec = String(multicastCodec && multicastCodec.value || 'PCMU').toUpperCase();
    return Number(MC_CODEC_MAX_MS[codec] || MC_MAX_MS);
  }

  function syncCodecNotes(codecChanged) {
    if (!multicastCodec) return;
    var codec = String(multicastCodec.value || '').toUpperCase();
    var hasStaticPayload = Object.prototype.hasOwnProperty.call(MC_CODEC_STATIC_PT, codec);
    if (multicastPayloadType) {
      if (hasStaticPayload) {
        multicastPayloadType.value = String(MC_CODEC_STATIC_PT[codec]);
        multicastPayloadType.readOnly = true;
      } else {
        multicastPayloadType.readOnly = false;
        if (codecChanged) multicastPayloadType.value = String(MC_CODEC_DEFAULT_PT[codec] || 96);
      }
    }
    var isHd = codec !== 'PCMU' && codec !== 'PCMA';
    if (codecHdInfoText) {
      codecHdInfoText.textContent = MC_SHOW_DOCS
        ? "Many telephony endpoints don't support HD audio for multicast streams. For more information, view documentation."
        : "Many telephony endpoints don't support HD audio for multicast streams";
    }
    if (codecHdInfo) codecHdInfo.style.display = isHd ? '' : 'none';
    if (packetMs) packetMs.max = String(selectedCodecMaxPacketMs());
    var changed = codec !== String(MC_ORIGINAL_CODEC || '').toUpperCase()
      || Number(multicastPayloadType && multicastPayloadType.value) !== Number(MC_ORIGINAL_PT)
      || Number(packetMs && packetMs.value) !== Number(MC_ORIGINAL_PACKET_MS);
    if (codecChangeWarn) codecChangeWarn.style.display = (changed && MC_STREAM_ACTIVE) ? '' : 'none';
  }
  if (multicastCodec) multicastCodec.addEventListener('change', function() { syncCodecNotes(true); syncMulticastForm(); });
  syncCodecNotes(false);

  var standbyList = setupStreamList('standbyStreamList', 'standbySourcesInput');
  var emergencyList = setupStreamList('emergencyStreamList', 'emergencySourcesInput');

  function isIpv4Multicast(value) {
    var parts = String(value || '').trim().split('.');
    if (parts.length !== 4) return false;
    var octets = parts.map(function(p) { return Number(p); });
    if (octets.some(function(o, i) { return !Number.isInteger(o) || o < 0 || o > 255 || String(o) !== parts[i]; })) return false;
    return octets[0] >= 224 && octets[0] <= 239;
  }
  function isIpv6Multicast(value) {
    var normalized = String(value || '').trim().toLowerCase();
    if (normalized.indexOf(':') < 0 || !/^[0-9a-f:.]+$/.test(normalized)) return false;
    var first = normalized.split(':', 1)[0];
    return first.length > 0 && first.length <= 4 && first.indexOf('ff') === 0;
  }
  function isMulticastAddress(value) { return isIpv4Multicast(value) || isIpv6Multicast(value); }
  function isValidPayloadType(value) {
    var pt = Number(value);
    if (!Number.isInteger(pt)) return false;
    var codec = String(multicastCodec && multicastCodec.value || 'PCMU').toUpperCase();
    if (Object.prototype.hasOwnProperty.call(MC_CODEC_STATIC_PT, codec)) return pt === Number(MC_CODEC_STATIC_PT[codec]);
    return pt >= 96 && pt <= 127;
  }
  function isValidPacketMs(value) { var ms = Number(value); return Number.isInteger(ms) && ms >= MC_MIN_MS && ms <= selectedCodecMaxPacketMs() && ms % 20 === 0; }
  function packetSizeError() {
    var maxMs = selectedCodecMaxPacketMs();
    return maxMs < MC_MAX_MS
      ? 'Packet size must be a 20 ms increment between 20 and ' + maxMs + ' ms for the selected format.'
      : 'Packet size must be a 20 ms increment between 20 and 200 ms.';
  }

  function syncStandbyVisibility() {
    var mode = getStandbyMode();
    if (standbyRebroadcast) standbyRebroadcast.classList.toggle('show', mode === 'rebroadcast');
    var action = standbyMsgAction ? standbyMsgAction.value : 'keep';
    if (standbyKeepText) standbyKeepText.style.display = action === 'keep' ? '' : 'none';
    if (standbyThresholdText) standbyThresholdText.style.display = action === 'keep' ? 'none' : '';
    if (standbyOrHigher) standbyOrHigher.style.display = (standbyMsgPriority && standbyMsgPriority.value === 'Emergency') ? 'none' : '';
    if (standbyEmergency) standbyEmergency.classList.toggle('show', mode === 'rebroadcast' && action === 'emergency');
    if (mutePriorityOrHigher) mutePriorityOrHigher.style.display = (mutePriority && mutePriority.value === 'Emergency') ? 'none' : '';
  }

  function syncMulticastForm() {
    var errors = [];
    if (!isMulticastAddress(multicastAddress.value)) errors.push('Enter a multicast address.');
    var portValidity = multicastPort.validity;
    var portError = portValidity.valueMissing || portValidity.badInput || portValidity.rangeUnderflow || portValidity.rangeOverflow || portValidity.stepMismatch
      ? (multicastPort.step === '2' ? 'Enter an even UDP port.' : 'Enter a valid UDP port.') : '';
    if (portError) errors.push(portError);
    if (!isValidPayloadType(multicastPayloadType.value)) errors.push('Use the assigned static RTP payload type or a dynamic value between 96 and 127.');
    if (!isValidPacketMs(packetMs.value)) errors.push(packetSizeError());
    var mode = getStandbyMode();
    if (mode === 'rebroadcast') {
      if (standbyList && standbyList.count() === 0) errors.push('Add at least one background audio source.');
      if (standbyList && standbyList.invalid()) errors.push('Choose a valid Network or Line-in source.');
      if (standbyMsgAction && standbyMsgAction.value === 'emergency') {
        if (emergencyList && emergencyList.count() === 0) errors.push('Add at least one emergency stream.');
        if (emergencyList && emergencyList.invalid()) errors.push('Choose a valid Network or Line-in emergency source.');
      }
    }
    multicastAddress.setCustomValidity(errors.some(function(e) { return e.indexOf('multicast') >= 0; }) ? 'Enter a multicast address.' : '');
    multicastPort.setCustomValidity(portError);
    multicastPayloadType.setCustomValidity(errors.some(function(e) { return e.indexOf('payload type') >= 0; }) ? 'Enter a valid RTP payload type.' : '');
    packetMs.setCustomValidity(errors.some(function(e) { return e.indexOf('Packet size') >= 0; }) ? packetSizeError() : '');
    multicastClientError.textContent = errors.join(' ');
    multicastClientError.style.display = errors.length ? 'block' : 'none';
    saveMulticastRtp.disabled = errors.length > 0;
    return errors.length === 0;
  }

  [multicastAddress, multicastPort, multicastPayloadType, packetMs].forEach(function(input) { input.addEventListener('input', function() { syncCodecNotes(false); syncMulticastForm(); }); });
  Array.prototype.forEach.call(standbyModeRadios, function(radio) {
    radio.addEventListener('change', function() { syncStandbyVisibility(); syncMulticastForm(); });
  });
  if (standbyMsgAction) standbyMsgAction.addEventListener('change', function() { syncStandbyVisibility(); syncMulticastForm(); });
  if (standbyMsgPriority) standbyMsgPriority.addEventListener('change', syncStandbyVisibility);
  if (mutePriority) mutePriority.addEventListener('change', syncStandbyVisibility);
  if (multicastForm) multicastForm.addEventListener('submit', function(event) {
    syncStandbyVisibility();
    if (!syncMulticastForm()) { event.preventDefault(); multicastForm.reportValidity(); }
  });
  document.addEventListener('input', function(event) {
    if (event.target && event.target.classList && event.target.classList.contains('stream-url')) syncMulticastForm();
  });
  document.addEventListener('click', function(event) {
    if (event.target && event.target.closest && event.target.closest('.icon-btn')) setTimeout(syncMulticastForm, 0);
  });
  syncStandbyVisibility();
  syncMulticastForm();
})();
</script>"""


MULTICAST_RTP_FORM_CSS = """<style>
.standby-block{display:none;grid-template-columns:1fr;gap:10px;border:1px solid #e6e8eb;border-radius:6px;padding:12px;margin-top:4px}
.standby-block.show{display:grid}
.stream-list{display:grid;gap:8px}
.stream-row{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.stream-row .drag-handle{cursor:grab;color:#9aa0a6;font-size:15px;line-height:1;user-select:none;padding:0 2px}
.stream-row.dragging{opacity:.5}
.stream-url{flex:1 1 160px;width:auto;min-width:130px}
.source-kind{flex:0 0 105px;width:105px}.source-linein,.source-fallback{flex:1 1 150px;width:auto;min-width:130px}.source-silence{flex:1 1 170px;width:165px;min-width:130px}
.icon-btn{background:transparent;border:0;padding:2px 4px;margin:0;color:#5f6368;cursor:pointer;font-size:14px;line-height:1;border-radius:0;box-shadow:none}
.icon-btn:hover{color:var(--ops-accent)}
.icon-btn.trash{color:#C62828}
.icon-btn.trash:hover{color:#B71C1C}
.icon-btn:disabled{opacity:.35;cursor:default}
.stream-warn{display:none;align-items:center;gap:4px;color:#B7791F;font-size:.82em;white-space:nowrap}
.stream-warn.show{display:inline-flex}
.stream-priority-line{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-top:6px;line-height:1.9}
.stream-priority-line select{width:auto;min-width:0;display:inline-block}
.amp-grid{display:grid;gap:8px;margin-top:6px}
.amp-row{display:flex;align-items:center;justify-content:space-between;gap:12px}
.amp-row .amp-label{flex:1 1 auto;min-width:0}
.amp-row select{width:auto;min-width:120px;flex:0 0 auto}
.amp-mute-line{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-top:2px;line-height:1.9}
.amp-mute-line select{width:auto;min-width:0;display:inline-block}
.amp-check{display:inline-flex;align-items:center;gap:6px}
.amp-check input{width:auto;margin:0}
.stream-hint{color:#5f6368;font-size:.84em;margin:2px 0 0}
.standby-mode-control{max-width:360px}
.mdc-radio-group{display:grid;gap:2px}
.mdc-radio-row{display:flex;align-items:flex-start;gap:10px;padding:8px;border-radius:6px;cursor:pointer;position:relative}
.mdc-radio-row:hover{background:rgba(25,118,210,.06)}
.mdc-radio-input{position:absolute;opacity:0;width:0;height:0;margin:0}
.mdc-radio-circle{flex:0 0 auto;position:relative;width:20px;height:20px;margin-top:1px;border:2px solid #5f6368;border-radius:50%;box-sizing:border-box;transition:border-color .15s ease}
.mdc-radio-circle::after{content:"";position:absolute;top:50%;left:50%;width:10px;height:10px;border-radius:50%;background:var(--ops-accent);transform:translate(-50%,-50%) scale(0);transition:transform .15s ease}
.mdc-radio-input:checked + .mdc-radio-circle{border-color:var(--ops-accent)}
.mdc-radio-input:checked + .mdc-radio-circle::after{transform:translate(-50%,-50%) scale(1)}
.mdc-radio-input:focus-visible + .mdc-radio-circle{box-shadow:0 0 0 4px rgba(25,118,210,.2)}
.mdc-radio-text{display:flex;flex-direction:column;line-height:1.35}
.mdc-radio-title{font-size:.95em}
.mdc-radio-desc{color:#5f6368;font-size:.82em}
.codec-note{display:flex;align-items:flex-start;gap:6px;font-size:.84em;margin:4px 0 0;max-width:360px}
.codec-note .codec-note-icon{flex:0 0 auto;line-height:1.4}
.codec-note.warn{color:#B7791F}
.codec-note.info{color:var(--ops-accent)}
@media(prefers-color-scheme:dark){.standby-block{border-color:#333}.icon-btn{color:#bbb}.icon-btn.trash{color:#EF9A9A}.stream-warn{color:#F6C244}.stream-hint{color:#aaa}.codec-note.warn{color:#F6C244}.codec-note.info{color:#64B5F6}.mdc-radio-row:hover{background:rgba(100,181,246,.12)}.mdc-radio-circle{border-color:#aaa}.mdc-radio-circle::after{background:#64B5F6}.mdc-radio-input:checked + .mdc-radio-circle{border-color:#64B5F6}.mdc-radio-desc{color:#aaa}}
</style>"""


def multicast_rtp_show_online_docs():
    """Read the server's show_online_docs setting (defaults to enabled)."""
    try:
        conn = get_db_connection()
    except Exception:
        return True
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM systemsettings WHERE parameter=%s LIMIT 1", ("show_online_docs",))
            row = cur.fetchone()
        if not row:
            return True
        value = row.get("value") if isinstance(row, dict) else row[0]
        return str(value if value is not None else "1") == "1"
    except Exception:
        return True
    finally:
        conn.close()


def multicast_rtp_endpoint_streaming(row_id):
    """True when the resident channel for this endpoint is currently emitting
    audio (an active broadcast, or rebroadcast background music)."""
    with loaded_modules_lock:
        mod = loaded_modules.get(MULTICAST_RTP_MODULE)
    if mod is None or not hasattr(mod, "endpoint_streaming"):
        return False


def multicast_rtp_opposite_pairs(direction):
    opposite = "input" if str(direction).lower() == "output" else "output"
    try:
        return [[str(row.get("address") or ""), int(row.get("port") or 0)] for row in multicast_rtp_rows() if str(row.get("direction") or "output").lower() == opposite]
    except Exception:
        return []
    try:
        return bool(mod.endpoint_streaming(row_id))
    except Exception:
        return False


def bell_gain_field(value):
    gain = multicast_rtp_clean_gain(value, MULTICAST_RTP_AMP_DEFAULTS["amp_bell"])
    if not read_bells_enabled(get_db_connection):
        return f'<input type="hidden" name="amp_bell" value="{h(gain)}">'
    options = multicast_rtp_gain_options(gain)
    return ('<div class="amp-row"><span class="amp-label">Amplify audio on bell</span>'
            f'<select class="control short-control" name="amp_bell">{options}</select></div>')


def multicast_rtp_require_even_ports():
    rows = sip_query_all(
        "SELECT value FROM systemsettings WHERE parameter=%s",
        (MULTICAST_RTP_ALLOW_ODD_PORTS_SETTING,),
    )
    return not rows or rows[0]["value"] != "1"


def multicast_rtp_port_attributes(require_even):
    return 'min="2" max="65534" step="2"' if require_even else 'min="1" max="65535" step="1"'


def multicast_rtp_form_html(values, error, submit_label, stream_active=False, *, require_even=True):
    error_html = f'<div class="error">{h(error)}</div>' if error else ""
    show_docs = multicast_rtp_show_online_docs()
    linein_endpoints = sound_card_input_sources()
    selected_codec = str(values.get("codec") or "PCMU").strip().upper()
    selected_payload_type = multicast_rtp_clean_payload_type(values.get("payload_type"), selected_codec)
    payload_type_readonly = " readonly" if selected_codec in MULTICAST_RTP_STATIC_PAYLOAD_TYPES else ""
    codec_options = "".join(
        f'<option value="{h(codec)}"{" selected" if selected_codec == codec else ""}>{h(label)}</option>'
        for codec, label in MULTICAST_RTP_CODEC_OPTIONS
    )
    standby_mode = str(values.get("standby_mode") or "stop").strip().lower()
    if standby_mode not in MULTICAST_RTP_STANDBY_MODES:
        standby_mode = "stop"
    standby_mode_radios = "".join(
        '<label class="mdc-radio-row">'
        f'<input type="radio" class="mdc-radio-input" name="standby_mode" value="{h(value)}"'
        f' id="standbyMode_{h(value)}"{" checked" if standby_mode == value else ""}>'
        '<span class="mdc-radio-circle"></span>'
        '<span class="mdc-radio-text">'
        f'<span class="mdc-radio-title">{h(title)}</span>'
        f'<span class="mdc-radio-desc">{h(desc)}</span>'
        '</span>'
        '</label>'
        for value, title, desc in (
            ("stop", "Stop stream", "Recommended for phones"),
            ("rebroadcast", "Rebroadcast external source", "Play background audio while idle"),
            ("silence", "Send silent frames", "Useful for debugging"),
        )
    )
    msg_action = str(values.get("standby_msg_action") or "stop").strip().lower()
    if msg_action not in MULTICAST_RTP_STANDBY_MSG_ACTIONS:
        msg_action = "stop"
    msg_action_options = "".join(
        f'<option value="{h(value)}"{" selected" if msg_action == value else ""}>{h(label)}</option>'
        for value, label in (
            ("keep", "Keep rebroadcasting audio"),
            ("stop", "Stop audio"),
            ("silence", "Send silence frames"),
            ("emergency", "Switch to emergency streams"),
        )
    )
    msg_priority = str(values.get("standby_msg_priority") or "Emergency").strip().title()
    if msg_priority not in VALID_MESSAGE_PRIORITIES:
        msg_priority = "Emergency"
    priority_options = "".join(
        f'<option value="{h(name)}"{" selected" if msg_priority == name else ""}>{h(name)}</option>'
        for name in ("Low", "Normal", "High", "Emergency")
    )
    amp_master_options = multicast_rtp_gain_options(multicast_rtp_clean_gain(values.get("amp_master"), MULTICAST_RTP_AMP_DEFAULTS["amp_master"]))
    amp_page_options = multicast_rtp_gain_options(multicast_rtp_clean_gain(values.get("amp_page"), MULTICAST_RTP_AMP_DEFAULTS["amp_page"]))
    amp_message_options = multicast_rtp_gain_options(multicast_rtp_clean_gain(values.get("amp_message"), MULTICAST_RTP_AMP_DEFAULTS["amp_message"]))
    amp_linein_broadcast_options = multicast_rtp_gain_options(multicast_rtp_clean_gain(values.get("amp_linein_broadcast"), MULTICAST_RTP_LINEIN_AMP_DEFAULT))
    mute_priority = str(values.get("mute_priority") or "High").strip().title()
    if mute_priority not in VALID_MESSAGE_PRIORITIES:
        mute_priority = "High"
    mute_priority_options = "".join(
        f'<option value="{h(name)}"{" selected" if mute_priority == name else ""}>{h(name)}</option>'
        for name in ("Low", "Normal", "High", "Emergency")
    )
    mute_priority_checked = " checked" if str(values.get("mute_priority_enabled") or "").strip() in ("1", "on", "true", "yes") else ""
    mute_or_higher_style = ' style="display:none"' if mute_priority == "Emergency" else ""
    try:
        standby_sources_list = json.loads(values.get("standby_sources") or "[]")
        if not isinstance(standby_sources_list, list):
            standby_sources_list = []
    except (ValueError, TypeError):
        standby_sources_list = []
    try:
        emergency_sources_list = json.loads(values.get("emergency_sources") or "[]")
        if not isinstance(emergency_sources_list, list):
            emergency_sources_list = []
    except (ValueError, TypeError):
        emergency_sources_list = []
    conflicts = multicast_rtp_standby_port_conflicts(standby_sources_list + emergency_sources_list)
    standby_sources_attr = h(json.dumps(standby_sources_list))
    emergency_sources_attr = h(json.dumps(emergency_sources_list))
    rebroadcast_show = " show" if standby_mode == "rebroadcast" else ""
    emergency_show = " show" if (standby_mode == "rebroadcast" and msg_action == "emergency") else ""
    js_config = (
        "<script>\n"
        f"const STANDBY_PLACEHOLDER = {json.dumps(MULTICAST_RTP_STANDBY_SOURCE_PLACEHOLDER)};\n"
        f"const STANDBY_MAX_SOURCES = {MULTICAST_RTP_MAX_STANDBY_SOURCES};\n"
        f"const LINEIN_ENDPOINTS = {json.dumps(linein_endpoints)};\n"
        f"const STANDBY_PORT_CONFLICTS = {json.dumps(conflicts)};\n"
        f"const MC_MIN_MS = {MULTICAST_RTP_MIN_PACKET_MS};\n"
        f"const MC_MAX_MS = {MULTICAST_RTP_MAX_PACKET_MS};\n"
        f"const MC_CODEC_MAX_MS = {json.dumps({codec: multicast_rtp_codec_max_packet_ms(codec) for codec in MULTICAST_RTP_CODECS})};\n"
        f"const MC_CODEC_DEFAULT_PT = {json.dumps(MULTICAST_RTP_CODECS)};\n"
        f"const MC_CODEC_STATIC_PT = {json.dumps(MULTICAST_RTP_STATIC_PAYLOAD_TYPES)};\n"
        f"const MC_ORIGINAL_CODEC = {json.dumps(str(values.get('codec') or 'PCMU').strip().upper())};\n"
        f"const MC_ORIGINAL_PT = {json.dumps(selected_payload_type)};\n"
        f"const MC_ORIGINAL_PACKET_MS = {json.dumps(multicast_rtp_clean_packet_ms(values.get('packet_ms') or MULTICAST_RTP_DEFAULT_PACKET_MS))};\n"
        f"const MC_STREAM_ACTIVE = {json.dumps(bool(stream_active))};\n"
        f"const MC_SHOW_DOCS = {json.dumps(bool(show_docs))};\n"
        f"const MC_OPPOSITE_PAIRS = {json.dumps(multicast_rtp_opposite_pairs('output'))};\n"
        "</script>"
    )
    body = f"""{MULTICAST_RTP_FORM_CSS}{error_html}<form method="post" class="grid form-surface" id="multicastRtpForm">
<div class="notice">{h(MULTICAST_RTP_WARNING)}</div>
<div class="row"><label>Name</label><input class="control" name="name" value="{h(values.get("name"))}" required></div>
<div class="row"><label>Multicast Address</label><input class="control" name="address" id="multicastAddress" value="{h(values.get("address"))}" required></div>
<div class="row"><label>Port</label><input class="control short-control" type="number" name="port" id="multicastPort" value="{h(values.get("port"))}" {multicast_rtp_port_attributes(require_even)} required></div>
<div class="row"><label>Codec</label><select class="control short-control" name="codec" id="multicastCodec">{codec_options}</select></div>
<div class="codec-note warn" id="codecChangeWarn" style="display:none"><span class="codec-note-icon">&#9888;</span><span>Changing codec, payload type, or packet size will cause audio to stop momentarily</span></div>
<div class="codec-note info" id="codecHdInfo" style="display:none"><span class="codec-note-icon">&#9432;</span><span id="codecHdInfoText"></span></div>
<div class="row"><label>On standby</label><div class="mdc-radio-group standby-mode-control" id="standbyMode">{standby_mode_radios}</div></div>
<div class="standby-block{rebroadcast_show}" id="standbyRebroadcast">
  <label>Background audio source</label>
  <input type="hidden" name="standby_sources" id="standbySourcesInput" value="{standby_sources_attr}">
  <div class="stream-list" id="standbyStreamList"></div>
  <div class="stream-priority-line">
    <select class="control short-control" name="standby_msg_action" id="standbyMsgAction">{msg_action_options}</select>
    <span id="standbyKeepText">during standby when a message is in effect</span>
    <span id="standbyThresholdText">when a message of <select class="control short-control" name="standby_msg_priority" id="standbyMsgPriority">{priority_options}</select> priority <span id="standbyOrHigher">or higher </span>is in effect while in standby</span>
  </div>
  <div class="standby-block{emergency_show}" id="standbyEmergency">
    <label>Emergency streams</label>
    <input type="hidden" name="emergency_sources" id="emergencySourcesInput" value="{emergency_sources_attr}">
    <div class="stream-list" id="emergencyStreamList"></div>
  </div>
  <div class="amp-grid">
    <div class="amp-row"><span class="amp-label">Amplify audio</span><select class="control short-control" name="amp_master">{amp_master_options}</select></div>
    <div class="amp-row"><span class="amp-label">Amplify audio on page</span><select class="control short-control" name="amp_page">{amp_page_options}</select></div>
    {bell_gain_field(values.get("amp_bell"))}
    <div class="amp-row"><span class="amp-label">Amplify audio on message</span><select class="control short-control" name="amp_message">{amp_message_options}</select></div>
    <div class="amp-row"><span class="amp-label">Amplify audio on line-in (Sound cards &amp; RTP input)</span><select class="control short-control" name="amp_linein_broadcast">{amp_linein_broadcast_options}</select></div>
  </div>
  <div class="amp-mute-line">
    <label class="amp-check"><input type="checkbox" name="mute_priority_enabled" id="mutePriorityEnabled" value="1"{mute_priority_checked}> Mute audio during broadcast of a message</label>
    <select class="control short-control" name="mute_priority" id="mutePriority">{mute_priority_options}</select>
    <span>priority <span id="mutePriorityOrHigher"{mute_or_higher_style}>or higher </span></span>
  </div>
</div>
<details class="advanced"><summary>Advanced options</summary><div class="advanced-body">
<div class="row"><label>RTP Payload Type</label><input class="control short-control" type="number" name="payload_type" id="multicastPayloadType" value="{selected_payload_type}" min="0" max="127" step="1" required{payload_type_readonly}></div>
<div class="row"><label>Maximum Packet Duration (ms)</label><input class="control short-control" type="number" name="packet_ms" id="packetMs" value="{h(values.get("packet_ms") or MULTICAST_RTP_DEFAULT_PACKET_MS)}" min="{MULTICAST_RTP_MIN_PACKET_MS}" max="{MULTICAST_RTP_MAX_PACKET_MS}" step="20" required></div>
</div></details>
<div class="error" id="multicastClientError" style="display:none"></div>
<button class="button" id="saveMulticastRtp" type="submit">{h(submit_label)}</button>
</form>"""
    loop_warning = '''<script>(function(){var form=document.getElementById('multicastRtpForm');form.addEventListener('submit',function(e){if(form.dataset.loopConfirmed==='1')return;var address=document.getElementById('multicastAddress').value.trim(),port=Number(document.getElementById('multicastPort').value);if(MC_OPPOSITE_PAIRS.some(function(pair){return pair[0]===address&&Number(pair[1])===port;})){if(!window.confirm('WARNING: An input multicast RTP stream already exists with this address and port. Creating may cause an infinite loop or cause unexpected results. Continue?')){e.preventDefault();e.stopImmediatePropagation();}else form.dataset.loopConfirmed='1';}},true);})();</script>'''
    return body + js_config + MULTICAST_RTP_FORM_SCRIPT + loop_warning


def multicast_rtp_input_form_html(values, error, submit_label, *, require_even=True):
    groups = sip_fetch_groups()
    selected = {str(item) for item in values.get("recipients", [])}
    group_items = "".join(
        f'<label class="md-checkbox-container"><input type="checkbox" name="recipients" value="{h(group.get("id"))}"'
        f'{" checked" if str(group.get("id")) in selected else ""}><span class="md-checkmark"></span>'
        f'<span class="md-checkbox-text">{h("All Recipients" if str(group.get("id")) == "0" else str(group.get("id")) + " - " + str(group.get("name") or ""))}</span></label>'
        for group in groups
    )
    try:
        source_ips = ", ".join(multicast_rtp_clean_source_ips(values.get("source_ips")))
    except ValueError:
        source_ips = ", ".join(values.get("source_ips") or []) if isinstance(values.get("source_ips"), (list, tuple)) else str(values.get("source_ips") or "")
    error_html = f'<div class="error">{h(error)}</div>' if error else ""
    opposite_pairs = json.dumps(multicast_rtp_opposite_pairs("input"))
    return f'''{error_html}<form method="post" class="grid form-surface" id="multicastRtpInputForm">
<div class="row"><label>Name</label><input class="control" name="name" value="{h(values.get("name"))}" required></div>
<div class="row"><label>Multicast Address</label><input class="control" name="address" value="{h(values.get("address"))}" required></div>
<div class="row"><label>Port</label><input class="control short-control" type="number" name="port" value="{h(values.get("port"))}" {multicast_rtp_port_attributes(require_even)} required></div>
<div class="row"><label>Source IP Restriction</label><input class="control" name="source_ips" value="{h(source_ips)}" placeholder="Add IP addresses to restrict to certain sources"><span class="meta">Separate multiple IP addresses with commas. If empty, any source may transmit.</span></div>
<div class="row recipient-row"><label>Recipients</label><details class="dropdown-checklist multi-select"><summary id="rtpRecipientsSummary">Select recipients</summary><div class="dropdown-panel">{group_items or '<span>No groups configured.</span>'}</div></details></div>
<div class="row"><label>Broadcast name</label><input class="control" name="broadcast_name" maxlength="255" value="{h(values.get("broadcast_name"))}"></div>
<div class="row"><label>Time limit (seconds)</label><input class="control short-control" type="number" name="maximum_duration" min="0" step="1" value="{h(values.get("maximum_duration") or 0)}"><span class="meta">Use 0 for no limit.</span></div>
<button class="button" type="submit">{h(submit_label)}</button>
</form><script>(function(){{var form=document.getElementById('multicastRtpInputForm'),details=document.querySelector('.recipient-row details'),summary=document.getElementById('rtpRecipientsSummary'),pairs={opposite_pairs};function sync(){{var names=Array.from(details.querySelectorAll('input:checked')).map(function(box){{return box.closest('label').querySelector('.md-checkbox-text').textContent.trim();}});summary.textContent=names.length?names.join(', '):'Select recipients';}}details.addEventListener('change',sync);sync();form.addEventListener('submit',function(e){{if(form.dataset.loopConfirmed==='1')return;var address=form.elements.address.value.trim(),port=Number(form.elements.port.value);if(pairs.some(function(pair){{return pair[0]===address&&Number(pair[1])===port;}})){{if(!window.confirm('WARNING: An output multicast RTP stream already exists with this address and port. Creating may cause an infinite loop or cause unexpected results. Continue?')){{e.preventDefault();}}else form.dataset.loopConfirmed='1';}}}});}})();</script>'''


class BuiltinMulticastRTPWeb:
    def forms(self):
        return {
            "stream": {"label": "Broadcast", "description": "Send a plain old multicast RTP stream for broadcasts. The vast majority of SME VoIP phones and speakers can subscribe to and accept these."},
            "input": {"label": "Receive", "description": "Rebroadcast audio from other devices or systems to Open Paging Server endpoints"},
        }

    def render_form(self, form_type, request, conn_factory, page, user):
        ensure_multicast_rtp_schema()
        error = ""
        is_input = form_type == "input"
        require_even = multicast_rtp_require_even_ports()
        values = ({
            "name": request.form.get("name", "") if request.method == "POST" else "",
            "address": request.form.get("address", "") if request.method == "POST" else "",
            "port": request.form.get("port", "") if request.method == "POST" else "",
            "source_ips": request.form.get("source_ips", "") if request.method == "POST" else "",
            "recipients": request.form.getlist("recipients") if request.method == "POST" else [],
            "broadcast_name": request.form.get("broadcast_name", "") if request.method == "POST" else "",
            "maximum_duration": request.form.get("maximum_duration", "0") if request.method == "POST" else "0",
        } if is_input else multicast_rtp_form_values(request.form if request.method == "POST" else None))
        if request.method == "POST":
            try:
                clean_values = multicast_rtp_clean_input_values if is_input else multicast_rtp_clean_values
                clean = clean_values(values, require_even=require_even)
                duplicate = sip_query_all(
                    f"SELECT id FROM `{MULTICAST_RTP_TABLE}` WHERE direction=%s AND address=%s AND port=%s LIMIT 1",
                    (clean["direction"], clean["address"], clean["port"]),
                )
                if duplicate:
                    raise ValueError("That multicast address and port already exists.")
                if is_input:
                    sip_execute(f"INSERT INTO `{MULTICAST_RTP_TABLE}` (`name`,`direction`,`address`,`port`,`source_ips`,`recipients`,`broadcast_name`,`maximum_duration`) VALUES (%s,'input',%s,%s,%s,%s,%s,%s)", (clean["name"], clean["address"], clean["port"], clean["source_ips"], clean["recipients"], clean["broadcast_name"], clean["maximum_duration"]))
                else:
                    sip_execute(
                    f"INSERT INTO `{MULTICAST_RTP_TABLE}` (`name`, `address`, `port`, `codec`, `payload_type`, `packet_ms`, `standby_mode`, `standby_sources`, `standby_msg_action`, `standby_msg_priority`, `emergency_sources`, `amp_master`, `amp_page`, `amp_bell`, `amp_message`, `amp_linein_broadcast`, `mute_priority_enabled`, `mute_priority`) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (clean["name"], clean["address"], clean["port"], clean["codec"], clean["payload_type"], clean["packet_ms"], clean["standby_mode"], clean["standby_sources"], clean["standby_msg_action"], clean["standby_msg_priority"], clean["emergency_sources"], clean["amp_master"], clean["amp_page"], clean["amp_bell"], clean["amp_message"], clean["amp_linein_broadcast"], clean["mute_priority_enabled"], clean["mute_priority"]),
                    )
                multicast_rtp_notify_config_changed()
                return page("Endpoint Saved", "<script>window.top.location.href='/admin/manage-endpoints'</script><p>Endpoint saved.</p>", "endpoints", user)
            except ValueError as exc:
                error = str(exc)
        if is_input:
            body = multicast_rtp_input_form_html(values, error, "Add Multicast RTP Input", require_even=require_even)
        else:
            body = multicast_rtp_form_html(values, error, "Add Multicast RTP", require_even=require_even)
        return page(MULTICAST_RTP_NAME, sip_form_frame(body), "endpoints", user)

    def render_action(self, action, endpoint_id, request, conn_factory, page, user):
        ensure_multicast_rtp_schema()
        kind, _, row_id = str(endpoint_id or "").partition("-")
        if action not in {"edit", "delete"} or kind not in {"stream", "input"} or not row_id.isdigit():
            return page("Endpoint Action", "<h1>Invalid endpoint action</h1>", "endpoints", user, status=400)
        row = multicast_rtp_row(row_id)
        if not row:
            return page("Endpoint Action", "<h1>Endpoint not found</h1>", "endpoints", user, status=404)
        is_input = str(row.get("direction") or "output").lower() == "input"
        if (kind == "input") != is_input:
            return page("Endpoint Action", "<h1>Endpoint not found</h1>", "endpoints", user, status=404)
        require_even = action == "edit" and multicast_rtp_require_even_ports()
        error = ""
        if request.method == "POST":
            if action == "delete":
                sip_execute(f"DELETE FROM `{MULTICAST_RTP_TABLE}` WHERE id=%s", (row_id,))
                multicast_rtp_notify_config_changed()
                return page("Endpoint Saved", "<script>window.top.location.href='/admin/manage-endpoints'</script><p>Endpoint saved.</p>", "endpoints", user)
            values = ({"name": request.form.get("name", ""), "address": request.form.get("address", ""),
                "port": request.form.get("port", ""), "source_ips": request.form.get("source_ips", ""),
                "recipients": request.form.getlist("recipients"), "broadcast_name": request.form.get("broadcast_name", ""),
                "maximum_duration": request.form.get("maximum_duration", "0")} if is_input else multicast_rtp_form_values(request.form, row))
            try:
                clean_values = multicast_rtp_clean_input_values if is_input else multicast_rtp_clean_values
                clean = clean_values(values, require_even=require_even)
                duplicate = sip_query_all(
                    f"SELECT id FROM `{MULTICAST_RTP_TABLE}` WHERE direction=%s AND address=%s AND port=%s AND id<>%s LIMIT 1",
                    (clean["direction"], clean["address"], clean["port"], row_id),
                )
                if duplicate:
                    raise ValueError("That multicast address and port already exists.")
                if is_input:
                    sip_execute(f"UPDATE `{MULTICAST_RTP_TABLE}` SET `name`=%s,`address`=%s,`port`=%s,`source_ips`=%s,`recipients`=%s,`broadcast_name`=%s,`maximum_duration`=%s WHERE id=%s", (clean["name"], clean["address"], clean["port"], clean["source_ips"], clean["recipients"], clean["broadcast_name"], clean["maximum_duration"], row_id))
                else:
                    sip_execute(
                    f"UPDATE `{MULTICAST_RTP_TABLE}` SET `name`=%s, `address`=%s, `port`=%s, `codec`=%s, `payload_type`=%s, `packet_ms`=%s, `standby_mode`=%s, `standby_sources`=%s, `standby_msg_action`=%s, `standby_msg_priority`=%s, `emergency_sources`=%s, `amp_master`=%s, `amp_page`=%s, `amp_bell`=%s, `amp_message`=%s, `amp_linein_broadcast`=%s, `mute_priority_enabled`=%s, `mute_priority`=%s WHERE id=%s",
                    (clean["name"], clean["address"], clean["port"], clean["codec"], clean["payload_type"], clean["packet_ms"], clean["standby_mode"], clean["standby_sources"], clean["standby_msg_action"], clean["standby_msg_priority"], clean["emergency_sources"], clean["amp_master"], clean["amp_page"], clean["amp_bell"], clean["amp_message"], clean["amp_linein_broadcast"], clean["mute_priority_enabled"], clean["mute_priority"], row_id),
                    )
                multicast_rtp_notify_config_changed()
                return page("Endpoint Saved", "<script>window.top.location.href='/admin/manage-endpoints'</script><p>Endpoint saved.</p>", "endpoints", user)
            except ValueError as exc:
                error = str(exc)
                row.update(values)
        if action == "delete":
            error_html = f'<div class="error">{h(error)}</div>' if error else ""
            body = f"""{error_html}<form method="post" class="grid surface">
<p class="meta">Delete {h(row.get("name") or endpoint_id)}?</p>
<button class="danger" type="submit">Delete Endpoint</button></form>"""
        else:
            if is_input:
                try: recipients = json.loads(row.get("recipients") or "[]")
                except Exception: recipients = []
                try: source_ips = json.loads(row.get("source_ips") or "[]")
                except Exception: source_ips = []
                body = multicast_rtp_input_form_html({**row, "recipients": recipients, "source_ips": source_ips}, error, "Save Multicast RTP Input", require_even=require_even)
            else:
                body = multicast_rtp_form_html(multicast_rtp_form_values(None, row), error, "Save Multicast RTP", stream_active=multicast_rtp_endpoint_streaming(row_id), require_even=require_even)
        return page("Endpoint Action", sip_form_frame(body), "endpoints", user)

    def render_settings(self, request, conn_factory, page, user):
        return page(MULTICAST_RTP_NAME, "<p>No additional settings are required for Multicast RTP.</p>", "endpoints", user)


class MulticastRTPSender:
    def __init__(self, row):
        self.row_id = str(row.get("id") or "")
        self.address = multicast_rtp_normalize_address(row.get("address"))
        self.port = multicast_rtp_clean_port(row.get("port"))
        self.codec = multicast_rtp_clean_codec(row.get("codec") or "PCMU")
        self.packet_ms = multicast_rtp_clean_packet_ms(row.get("packet_ms") or MULTICAST_RTP_DEFAULT_PACKET_MS)
        max_packet_ms = multicast_rtp_codec_max_packet_ms(self.codec)
        if self.packet_ms > max_packet_ms:
            raise ValueError(f"Packet size for {multicast_rtp_codec_label(self.codec)} must not exceed {max_packet_ms} ms.")
        self.payload_type = multicast_rtp_clean_payload_type(row.get("payload_type"), self.codec)
        self.frames_per_packet = max(1, self.packet_ms // MULTICAST_RTP_FRAME_MS)
        self.pending_payload = bytearray()
        self.pending_frames = 0
        self.codec_encoder = None
        self.pcm_transcoder = MulticastPcmTranscoder(self.codec) if self.codec in MULTICAST_RTP_PCM_FORMATS else None
        self.codec_info = MULTICAST_RTP_PCM_FORMATS.get(self.codec) or SIP_EDGE_CODEC_PAYLOADS.get(self.codec, {})
        self.clock_rate = int(self.codec_info.get("sample_rate", 0) or 0)
        if not self.clock_rate:
            self.clock_rate = int(self.codec_info.get("samples_per_frame", 160)) * 50
        self.samples_per_frame = self.clock_rate * MULTICAST_RTP_FRAME_MS // 1000
        self.pcm_sample_bytes = 0
        self.pcm_packet_samples = 0
        if self.codec in MULTICAST_RTP_PCM_FORMATS:
            self.pcm_sample_bytes = int(self.codec_info["channels"]) * int(self.codec_info["sample_width"])
            duration_samples = max(1, self.clock_rate * self.packet_ms // 1000)
            mtu_samples = max(1, MULTICAST_RTP_TARGET_MEDIA_BYTES // self.pcm_sample_bytes)
            self.pcm_packet_samples = min(duration_samples, mtu_samples)
        self.marker_next = True
        self.suppressed = False
        self.next_packet_send = time.monotonic()
        self.sequence = random.randrange(0, 65536)
        self.timestamp = random.randrange(0, 4294967296)
        self.ssrc = random.randrange(0, 4294967296)
        ip = ipaddress.ip_address(self.address)
        self.family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
        self.sock = socket.socket(self.family, socket.SOCK_DGRAM)
        if self.family == socket.AF_INET:
            self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
            interface = default_ipv4_multicast_interface()
            if interface:
                try:
                    self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(interface))
                except OSError:
                    pass
            self.destination = (self.address, self.port)
        else:
            self.sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 1)
            self.destination = (self.address, self.port, 0, 0)

    def encode_frame(self, payload):
        payload = normalize_endpoint_pcm_frame(payload, accept_legacy_ulaw=True)
        if self.pcm_transcoder is not None:
            return self.pcm_transcoder.feed(payload)
        encoded, self.codec_encoder = encode_edge_rtp_payload(
            self.codec,
            payload,
            encoder_state=self.codec_encoder,
        )
        return encoded

    def send_frame(self, payload):
        self.suppressed = False
        frame = self.encode_frame(payload)
        if not frame:
            return
        self.pending_payload.extend(frame)
        if self.pcm_sample_bytes:
            packet_bytes = self.pcm_packet_samples * self.pcm_sample_bytes
            while len(self.pending_payload) >= packet_bytes:
                packet = bytes(self.pending_payload[:packet_bytes])
                del self.pending_payload[:packet_bytes]
                self._send_packet(packet, self.pcm_packet_samples)
            return
        self.pending_frames += 1
        if self.pending_frames >= self.frames_per_packet:
            self.flush()

    def _send_packet(self, payload, timestamp_samples):
        if self.pcm_sample_bytes:
            now = time.monotonic()
            wait_for = self.next_packet_send - now
            if wait_for > 0:
                time.sleep(wait_for)
                now = time.monotonic()
            elif wait_for < -0.1:
                self.next_packet_send = now
        marker = 0x80 if self.marker_next else 0
        header = struct.pack(
            "!BBHII",
            0x80,
            marker | self.payload_type,
            self.sequence,
            self.timestamp,
            self.ssrc,
        )
        self.sock.sendto(header + bytes(payload), self.destination)
        self.marker_next = False
        self.sequence = (self.sequence + 1) & 0xFFFF
        self.timestamp = (self.timestamp + int(timestamp_samples)) & 0xFFFFFFFF
        if self.pcm_sample_bytes:
            self.next_packet_send += int(timestamp_samples) / float(self.clock_rate)

    def flush(self):
        if not self.pending_payload:
            return
        if self.pcm_sample_bytes:
            sample_count = len(self.pending_payload) // self.pcm_sample_bytes
            payload_bytes = sample_count * self.pcm_sample_bytes
            if sample_count:
                self._send_packet(bytes(self.pending_payload[:payload_bytes]), sample_count)
        elif self.pending_frames > 0:
            self._send_packet(
                bytes(self.pending_payload),
                self.pending_frames * self.samples_per_frame,
            )
        self.pending_payload.clear()
        self.pending_frames = 0

    def suppress_frame(self):
        """Advance the RTP media clock without incrementing the sequence."""
        if not self.suppressed:
            if self.pcm_transcoder is not None:
                self.pending_payload.extend(self.pcm_transcoder.drain())
            self.flush()
            if self.pcm_transcoder is not None:
                self.pcm_transcoder.close()
                self.pcm_transcoder = MulticastPcmTranscoder(self.codec)
            self.suppressed = True
        self.timestamp = (self.timestamp + self.samples_per_frame) & 0xFFFFFFFF
        self.marker_next = True
        self.next_packet_send = time.monotonic()

    def close(self):
        try:
            if self.pcm_transcoder is not None:
                self.pending_payload.extend(self.pcm_transcoder.drain())
            self.flush()
        finally:
            try:
                closer = getattr(self.codec_encoder, "close", None)
                if callable(closer):
                    closer()
            finally:
                try:
                    if self.pcm_transcoder is not None:
                        self.pcm_transcoder.close()
                finally:
                    self.sock.close()


class MulticastRTPSource:
    def __init__(self, priority="Normal", klass="message", instant_ready=False, linein_gain="0"):
        self.lock = threading.Lock()
        self.partial_frame = bytearray()
        self.closed = False
        self.preroll_frames = 0
        self.ready_sent = False
        self.priority = priority if priority in VALID_MESSAGE_PRIORITIES else "Normal"
        self.klass = klass if klass in ("message", "page", "bell", "linein") else "message"
        self.instant_ready = bool(instant_ready)
        self.linein_gain = multicast_rtp_clean_gain(linein_gain, "0")
        self.had_audio = False

    def receive_audio(self, chunk):
        if not chunk:
            return
        with self.lock:
            if self.closed:
                return
            self.partial_frame.extend(chunk)
            max_bytes = LIVE_AUDIO_MAX_BUFFER_FRAMES * MULTICAST_RTP_FRAME_SIZE
            if len(self.partial_frame) > max_bytes:
                target_bytes = LIVE_AUDIO_TARGET_BUFFER_FRAMES * MULTICAST_RTP_FRAME_SIZE
                drop_bytes = len(self.partial_frame) - target_bytes


                drop_bytes -= drop_bytes % MULTICAST_RTP_FRAME_SIZE
                if drop_bytes > 0:
                    del self.partial_frame[:drop_bytes]
                    log(
                        f"multicast rtp live audio trim dropped_frames="
                        f"{drop_bytes // MULTICAST_RTP_FRAME_SIZE}"
                    )

    def next_frame(self, discard=False):
        with self.lock:
            if len(self.partial_frame) >= MULTICAST_RTP_FRAME_SIZE:
                frame = bytes(self.partial_frame[:MULTICAST_RTP_FRAME_SIZE])
                del self.partial_frame[:MULTICAST_RTP_FRAME_SIZE]
                self.had_audio = True
                if discard:
                    return None, False
                if self.linein_gain != "0":
                    frame = apply_gain_endpoint_pcm_frame(frame, self.linein_gain)
                return frame, False
            if self.closed and self.partial_frame:
                frame = bytes(self.partial_frame).ljust(MULTICAST_RTP_FRAME_SIZE, b"\x00")
                self.partial_frame.clear()
                self.had_audio = True
                if discard:
                    return None, True
                if self.linein_gain != "0":
                    frame = apply_gain_endpoint_pcm_frame(frame, self.linein_gain)
                return frame, True
            return None, self.closed and not self.partial_frame

    def is_emergency(self):
        return self.priority == "Emergency"

    def note_preroll_frame(self):
        with self.lock:
            if self.ready_sent:
                return False
            if self.instant_ready:
                self.ready_sent = True
                return True
            self.preroll_frames += 1
            if self.preroll_frames >= MULTICAST_RTP_READY_SILENCE_FRAMES:
                self.ready_sent = True
                return True
            return False

    def close(self):
        with self.lock:
            self.closed = True


STANDBY_BUFFER_FRAMES = 50
STANDBY_HEALTHY_WINDOW = 2.0
STANDBY_RECONNECT_BACKOFF = 1.0
STANDBY_HTTP_STALL_TIMEOUT = 10.0
MULTICAST_RTP_PT_TO_CODEC = {
    0: "PCMU",
    8: "PCMA",
    9: "G722",
    10: "L16-441",
    11: "L16-44M",
    111: "OPUS",
    121: "G7221C",
}


class StandbyReaderBase:
    def __init__(self, url):
        self.url = url
        self.frames = deque(maxlen=STANDBY_BUFFER_FRAMES)
        self.lock = threading.Lock()
        self.last_frame_ts = 0.0
        self.stop_event = threading.Event()
        self.thread = None

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._safe_run, daemon=True)
            self.thread.start()

    def _safe_run(self):
        try:
            self._run()
        except Exception as exc:
            log(f"standby source error url={self.url}: {exc}")

    def _run(self):
        raise NotImplementedError

    def _push_pcm(self, buffer):
        """Split a growing bytearray into canonical PCM frames, pushing complete
        ones. Returns the buffer trimmed to the trailing partial frame."""
        while len(buffer) >= MULTICAST_RTP_FRAME_SIZE:
            frame = bytes(buffer[:MULTICAST_RTP_FRAME_SIZE])
            del buffer[:MULTICAST_RTP_FRAME_SIZE]
            with self.lock:
                self.frames.append(frame)
                self.last_frame_ts = time.monotonic()
        return buffer

    def read_frame(self):
        with self.lock:
            if self.frames:
                return self.frames.popleft()
        return None

    def healthy(self):
        with self.lock:
            return (time.monotonic() - self.last_frame_ts) < STANDBY_HEALTHY_WINDOW

    def stop(self):
        self.stop_event.set()


class StandbyLineInReader:
    def __init__(self, source):
        self.endpoint_id = str(source.get("input_id") or "").strip()
        self.device_id = str(source.get("device_id") or "").strip()
        if not self.device_id and self.endpoint_id.isdigit():
            input_row = sound_card_row(self.endpoint_id)
            if input_row and str(input_row.get("direction") or "output").strip().lower() == "input":
                self.device_id = str(sound_card_input_config(input_row).get("device_id") or "").strip()
        self.shared_endpoint_id = ""
        self.fallback = str(source.get("fallback") or "unplugged").strip().lower()
        self.silence_seconds = max(1, int(source.get("silence_seconds") or 30))
        self.last_sequence = 0
        self.last_audio_ts = time.monotonic()
        self.latest_sequence = None
        self.latest_frame = None
        self.last_frame_ts = 0.0
        self.capture = None

    def start(self):
        if self.device_id:
            self.capture = sound_card_input_capture_acquire(self.device_id)
            self.shared_endpoint_id = self.capture.frame_key

    def healthy(self):
        if self.capture is not None:
            sequence, frame, frame_ts = self.capture.read_frame(self.last_sequence, timeout=0)
            if sequence is not None:
                self.latest_sequence = sequence
                self.latest_frame = frame
            self.last_frame_ts = frame_ts
            if frame:
                samples = struct.unpack("<1920h", frame)
                if sum(abs(sample) for sample in samples) / len(samples) > 180:
                    self.last_audio_ts = time.monotonic()
            if frame_ts > 0 and time.monotonic() - frame_ts < STANDBY_HEALTHY_WINDOW:
                return self.fallback != "silence" or time.monotonic() - self.last_audio_ts < self.silence_seconds
            return False
        if self.shared_endpoint_id:
            sequence, frame, frame_ts = sound_card_input_frame_state(self.shared_endpoint_id, self.last_sequence)
            if frame_ts > 0 and time.monotonic() - frame_ts < STANDBY_HEALTHY_WINDOW:
                if sequence is not None:
                    self.latest_sequence = sequence
                    self.latest_frame = frame
                self.last_frame_ts = frame_ts
                if frame:
                    samples = struct.unpack("<1920h", frame)
                    if sum(abs(sample) for sample in samples) / len(samples) > 180:
                        self.last_audio_ts = time.monotonic()
                return self.fallback != "silence" or time.monotonic() - self.last_audio_ts < self.silence_seconds
            return False
        if self.device_id:
            with self.lock:
                frame_ts = self.last_frame_ts
            if frame_ts <= 0 or time.monotonic() - frame_ts >= STANDBY_HEALTHY_WINDOW:
                return False
            return self.fallback != "silence" or time.monotonic() - self.last_audio_ts < self.silence_seconds
        sequence, frame, frame_ts = sound_card_input_frame_state(self.endpoint_id, self.last_sequence)
        self.latest_sequence = sequence
        self.latest_frame = frame
        self.last_frame_ts = frame_ts
        if frame_ts <= 0 or time.monotonic() - frame_ts >= STANDBY_HEALTHY_WINDOW:
            return False
        if sequence is not None and frame:
            samples = struct.unpack("<1920h", frame)
            if sum(abs(sample) for sample in samples) / len(samples) > 180:
                self.last_audio_ts = time.monotonic()
        return self.fallback != "silence" or time.monotonic() - self.last_audio_ts < self.silence_seconds

    def read_frame(self):
        if self.capture is not None:
            if self.latest_sequence is not None and self.latest_frame:
                self.last_sequence = self.latest_sequence
                return self.latest_frame
            return MULTICAST_RTP_SILENCE_FRAME
        if self.shared_endpoint_id:
            if self.latest_sequence is not None and self.latest_frame:
                self.last_sequence = self.latest_sequence
                return self.latest_frame
            return MULTICAST_RTP_SILENCE_FRAME
        if self.device_id:
            with self.lock:
                return self.frames.popleft() if self.frames else None
        if self.latest_sequence is not None and self.latest_frame:
            self.last_sequence = self.latest_sequence
            return self.latest_frame
        return MULTICAST_RTP_SILENCE_FRAME

    def stop(self):
        if self.capture is not None:
            sound_card_input_capture_release(self.capture)
            self.capture = None


class StandbyHttpReader(StandbyReaderBase):
    def _watch_process(self, proc, finished):
        started = time.monotonic()
        while not finished.wait(0.25):
            with self.lock:
                last_audio = max(started, self.last_frame_ts)
            if self.stop_event.is_set() or time.monotonic() - last_audio >= STANDBY_HTTP_STALL_TIMEOUT:
                proc.kill()
                return

    def _run(self):
        while not self.stop_event.is_set():
            try:
                proc = subprocess.Popen(
                    [
                        "ffmpeg", "-v", "quiet", "-nostdin",
                        "-i", self.url,
                        "-ar", str(ENDPOINT_PCM_SAMPLE_RATE), "-ac", str(ENDPOINT_PCM_CHANNELS),
                        "-f", "s16le", "-flush_packets", "1", "pipe:1",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                )
            except FileNotFoundError:
                log("standby source requires ffmpeg but it was not found")
                return
            except OSError:
                pass
            else:
                finished = threading.Event()
                watchdog = threading.Thread(target=self._watch_process, args=(proc, finished), daemon=True)
                watchdog.start()
                buffer = bytearray()
                try:
                    while not self.stop_event.is_set():
                        chunk = proc.stdout.read(MULTICAST_RTP_FRAME_SIZE)
                        if not chunk:
                            break
                        buffer.extend(chunk)
                        buffer = self._push_pcm(buffer)
                except OSError:
                    pass
                finally:
                    finished.set()
                    watchdog.join()
                    proc.kill()
                    proc.stdout.close()
                    proc.wait()
            if self.stop_event.wait(STANDBY_RECONNECT_BACKOFF):
                break


class StandbyRtpReader(StandbyReaderBase):
    def __init__(self, url, host, port, multicast):
        super().__init__(url)
        self.host = host
        self.port = port
        self.multicast = multicast

    def _open_socket(self):
        try:
            ip = ipaddress.ip_address(self.host)
            family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
        except ValueError:
            family = socket.AF_INET
        sock = socket.socket(family, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        bind_addr = "" if family == socket.AF_INET else "::"
        sock.bind((bind_addr, self.port))
        if self.multicast:
            if family == socket.AF_INET:
                mreq = struct.pack("4s4s", socket.inet_aton(self.host), socket.inet_aton("0.0.0.0"))
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            else:
                group = socket.inet_pton(socket.AF_INET6, self.host)
                mreq = group + struct.pack("@I", 0)
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_JOIN_GROUP, mreq)
        sock.settimeout(1.0)
        return sock

    def _expected_ips(self):
        if self.multicast:
            return None
        try:
            infos = socket.getaddrinfo(self.host, None, proto=socket.IPPROTO_UDP)
            return {info[4][0] for info in infos}
        except OSError:
            return None

    def _run(self):
        while not self.stop_event.is_set():
            sock = None
            try:
                sock = self._open_socket()
            except OSError as exc:
                log(f"standby rtp bind error url={self.url}: {exc}")
                if self.stop_event.wait(STANDBY_RECONNECT_BACKOFF):
                    break
                continue
            expected = self._expected_ips()
            decoder_state = None
            buffer = bytearray()
            try:
                while not self.stop_event.is_set():
                    try:
                        packet, addr = sock.recvfrom(65535)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    if expected is not None and addr[0] not in expected:
                        continue
                    if len(packet) < 12:
                        continue
                    payload_type = packet[1] & 0x7F
                    csrc_count = packet[0] & 0x0F
                    header_len = 12 + (csrc_count * 4)
                    payload = packet[header_len:]
                    if not payload:
                        continue
                    codec = MULTICAST_RTP_PT_TO_CODEC.get(payload_type)
                    if codec is None:
                        continue
                    try:
                        if codec in MULTICAST_RTP_PCM_FORMATS:
                            pcm = decode_multicast_pcm_payload(codec, payload)
                        else:
                            pcm, decoder_state = decode_edge_rtp_payload(codec, payload, decoder_state)
                    except Exception:
                        pcm = b""
                    if pcm:
                        buffer.extend(pcm)
                        buffer = self._push_pcm(buffer)
            finally:
                try:
                    sock.close()
                except Exception:
                    pass
            if self.stop_event.wait(STANDBY_RECONNECT_BACKOFF):
                break


def make_standby_reader(url):
    if isinstance(url, dict) and str(url.get("kind") or "network").strip().lower() == "linein":
        return StandbyLineInReader(url)
    parsed = multicast_rtp_parse_source(url)
    if parsed["kind"] == "http":
        return StandbyHttpReader(url)
    return StandbyRtpReader(url, parsed["host"], parsed["port"], parsed["kind"] == "multicast")


def standby_lenient_sources(value):
    urls = []
    if isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        text = str(value or "").strip()
        raw = []
        if text:
            try:
                parsed = json.loads(text)
                raw = parsed if isinstance(parsed, list) else [text]
            except (ValueError, TypeError):
                raw = text.splitlines()
    for item in raw:
        if isinstance(item, dict) and str(item.get("kind") or "network").strip().lower() == "linein":
            input_id = str(item.get("input_id") or "").strip()
            device_id = str(item.get("device_id") or "").strip()
            if not input_id or (not input_id.isdigit() and not device_id):
                continue
            fallback = str(item.get("fallback") or "unplugged").strip().lower()
            if fallback not in {"unplugged", "silence"}:
                fallback = "unplugged"
            try:
                silence_seconds = max(1, min(86400, int(item.get("silence_seconds", 30))))
            except (TypeError, ValueError):
                silence_seconds = 30
            urls.append({"kind": "linein", "input_id": input_id, "device_id": device_id, "fallback": fallback, "silence_seconds": silence_seconds})
            if len(urls) >= MULTICAST_RTP_MAX_STANDBY_SOURCES:
                break
            continue
        if isinstance(item, dict):
            item = item.get("address", item.get("url"))
        candidate = str(item or "").strip()
        if not candidate:
            continue
        try:
            multicast_rtp_parse_source(candidate)
        except ValueError:
            continue
        urls.append(candidate)
        if len(urls) >= MULTICAST_RTP_MAX_STANDBY_SOURCES:
            break
    return urls


def standby_params(row):
    mode = str(row.get("standby_mode") or "stop").strip().lower()
    if mode not in ("rebroadcast", "silence"):
        return None
    action = str(row.get("standby_msg_action") or "stop").strip().lower()
    if action not in MULTICAST_RTP_STANDBY_MSG_ACTIONS:
        action = "stop"
    priority = str(row.get("standby_msg_priority") or "Emergency").strip().title()
    if priority not in VALID_MESSAGE_PRIORITIES:
        priority = "Emergency"
    sources = standby_lenient_sources(row.get("standby_sources")) if mode == "rebroadcast" else []
    emergency = (
        standby_lenient_sources(row.get("emergency_sources"))
        if (mode == "rebroadcast" and action == "emergency")
        else []
    )
    mute_priority = str(row.get("mute_priority") or "High").strip().title()
    if mute_priority not in VALID_MESSAGE_PRIORITIES:
        mute_priority = "High"
    return {
        "mode": mode,
        "action": action,
        "priority": priority,
        "sources": sources,
        "emergency": emergency,
        "amp": {
            "master": multicast_rtp_clean_gain(row.get("amp_master"), MULTICAST_RTP_AMP_DEFAULTS["amp_master"]),
            "page": multicast_rtp_clean_gain(row.get("amp_page"), MULTICAST_RTP_AMP_DEFAULTS["amp_page"]),
            "bell": multicast_rtp_clean_gain(row.get("amp_bell"), MULTICAST_RTP_AMP_DEFAULTS["amp_bell"]),
            "message": multicast_rtp_clean_gain(row.get("amp_message"), MULTICAST_RTP_AMP_DEFAULTS["amp_message"]),
            "linein": multicast_rtp_clean_gain(row.get("amp_linein_broadcast"), MULTICAST_RTP_LINEIN_AMP_DEFAULT),
        },
        "mute_priority_enabled": str(row.get("mute_priority_enabled") or "0").strip() in ("1", "on", "true", "yes", "True"),
        "mute_priority": mute_priority,
    }


def standby_stream_key(row):
    """Structural signature that determines whether the underlying standby
    audio readers must be rebuilt. Only the mode and the actual source chains
    matter here — volume/priority/action tweaks are applied live without
    restarting the streams. The emergency chain only exists when the action is
    'emergency', so it is part of the structure."""
    params = standby_params(row)
    if params is None:
        return None
    emergency = tuple(params["emergency"]) if (params["action"] == "emergency" and params["emergency"]) else ()
    return (params["mode"], tuple(params["sources"]), emergency)


def standby_config_key(row):
    params = standby_params(row)
    if params is None:
        return None
    amp = params["amp"]
    return (
        params["mode"],
        params["action"],
        params["priority"],
        tuple(params["sources"]),
        tuple(params["emergency"]),
        amp["master"], amp["page"], amp["bell"], amp["message"], amp["linein"],
        params["mute_priority_enabled"], params["mute_priority"],
    )


class StandbySourceChain:
    def __init__(self, urls):
        self.readers = []
        for url in urls:
            try:
                self.readers.append(make_standby_reader(url))
            except ValueError:
                continue

    def start(self):
        for reader in self.readers:
            reader.start()

    def next_frame(self):
        for reader in self.readers:
            if reader.healthy():
                frame = reader.read_frame()
                pcm = coerce_endpoint_pcm_audio(frame)
                return pcm[:MULTICAST_RTP_FRAME_SIZE] if pcm else MULTICAST_RTP_SILENCE_FRAME
        return MULTICAST_RTP_SILENCE_FRAME

    def stop(self):
        for reader in self.readers:
            reader.stop()


class StandbyEngine:
    def __init__(self, row):
        params = standby_params(row) or {}
        self.mode = params.get("mode", "silence")
        self.msg_action = params.get("action", "keep")
        self.msg_priority = params.get("priority", "High")
        self.config_key = standby_config_key(row)
        self.stream_key = standby_stream_key(row)
        self.amp = params.get("amp") or dict(MULTICAST_RTP_AMP_DEFAULTS)
        self.amp = {
            "master": self.amp.get("master", "0"),
            "page": self.amp.get("page", "-10"),
            "bell": self.amp.get("bell", "0"),
            "message": self.amp.get("message", "mute"),
            "linein": self.amp.get("linein", MULTICAST_RTP_LINEIN_AMP_DEFAULT),
        }
        self.mute_priority_enabled = bool(params.get("mute_priority_enabled"))
        self.mute_priority = params.get("mute_priority", "High")
        self.normal = StandbySourceChain(params.get("sources", [])) if self.mode == "rebroadcast" else None
        self.emergency = (
            StandbySourceChain(params.get("emergency", []))
            if (self.mode == "rebroadcast" and self.msg_action == "emergency" and params.get("emergency"))
            else None
        )

    def amp_for_class(self, klass):
        """Return the gain spec ('mute' or int-string) that applies to the
        background while a broadcast of ``klass`` (page/linein/bell/message) is active.
        Falls back to the master gain for unknown classes."""
        return self.amp.get(klass, self.amp.get("master", "0"))

    def apply_live(self, row):
        """Update the parameters that can change without rebuilding the audio
        readers (volumes, message action/priority, mute-priority). Attributes
        are reassigned atomically so the broadcasting thread picks up the new
        values on its next frame with no stream restart."""
        params = standby_params(row) or {}
        amp = params.get("amp") or dict(MULTICAST_RTP_AMP_DEFAULTS)
        self.amp = {
            "master": amp.get("master", "0"),
            "page": amp.get("page", "-10"),
            "bell": amp.get("bell", "0"),
            "message": amp.get("message", "mute"),
            "linein": amp.get("linein", MULTICAST_RTP_LINEIN_AMP_DEFAULT),
        }
        self.msg_action = params.get("action", "keep")
        self.msg_priority = params.get("priority", "High")
        self.mute_priority_enabled = bool(params.get("mute_priority_enabled"))
        self.mute_priority = params.get("mute_priority", "High")
        self.config_key = standby_config_key(row)

    def start(self):
        if self.normal is not None:
            self.normal.start()
        if self.emergency is not None:
            self.emergency.start()

    def next_frame(self, context="normal"):
        if self.mode != "rebroadcast":
            return MULTICAST_RTP_SILENCE_FRAME
        chain = self.emergency if (context == "emergency" and self.emergency is not None) else self.normal
        if chain is None:
            return MULTICAST_RTP_SILENCE_FRAME
        return chain.next_frame()

    def stop(self):
        if self.normal is not None:
            self.normal.stop()
        if self.emergency is not None:
            self.emergency.stop()


def build_standby_engine(row):
    if standby_config_key(row) is None:
        return None
    engine = StandbyEngine(row)
    engine.start()
    return engine


class MulticastRTPEndpointChannel:
    def __init__(self, row, on_idle, *, send_enabled=None):
        self.key = str(row.get("id") or "")
        self.lock = threading.Lock()
        self.sender = MulticastRTPSender(row)
        self.sources = {}
        self.active_broadcasts = {}
        self.active_check_at = 0.0
        self.stop_event = threading.Event()
        self.idle_since = None
        self.closing = False
        self.on_idle = on_idle
        self.send_enabled = send_enabled
        self.standby = build_standby_engine(row)
        self.persistent = self.standby is not None
        self.codec_restart_until = 0.0
        self.pending_sender_row = None
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def is_streaming_audio(self):
        """True when the channel is actively emitting audio right now: either a
        broadcast source is attached, or the standby engine is rebroadcasting
        background music."""
        with self.lock:
            if self.sources:
                return True
            standby = self.standby
        return standby is not None and standby.mode == "rebroadcast"

    def update_config(self, row):
        """Apply configuration changes to the running standby engine. Volume,
        message action/priority and mute-priority changes are applied live
        without restarting the audio streams; only structural changes (mode or
        the source chains themselves) rebuild the engine. Setting standby to
        None (mode 'stop') lets the channel idle-close once no message is in
        effect."""
        try:
            new_codec = multicast_rtp_clean_codec(row.get("codec") or "PCMU")
            new_signature = (
                new_codec,
                multicast_rtp_clean_payload_type(row.get("payload_type"), new_codec),
                multicast_rtp_clean_packet_ms(row.get("packet_ms") or MULTICAST_RTP_DEFAULT_PACKET_MS),
            )
        except Exception:
            new_signature = None
        if new_signature is not None:
            with self.lock:
                sender = self.sender
                pending = self.pending_sender_row
            if pending is not None:
                try:
                    pending_codec = multicast_rtp_clean_codec(pending.get("codec") or "PCMU")
                    current_signature = (
                        pending_codec,
                        multicast_rtp_clean_payload_type(pending.get("payload_type"), pending_codec),
                        multicast_rtp_clean_packet_ms(pending.get("packet_ms") or MULTICAST_RTP_DEFAULT_PACKET_MS),
                    )
                except Exception:
                    current_signature = None
            else:
                current_signature = (
                    getattr(sender, "codec", None),
                    getattr(sender, "payload_type", None),
                    getattr(sender, "packet_ms", None),
                )
            if current_signature is not None and current_signature[0] is not None and new_signature != current_signature:
                with self.lock:
                    self.pending_sender_row = dict(row)
                    self.codec_restart_until = time.monotonic() + MULTICAST_RTP_CODEC_RESTART_SECONDS
        new_key = standby_config_key(row)
        new_stream = standby_stream_key(row)
        with self.lock:
            current = self.standby
            current_key = current.config_key if current is not None else None
            if new_key == current_key:
                return
            current_stream = current.stream_key if current is not None else None
            if current is not None and new_stream is not None and new_stream == current_stream:
                current.apply_live(row)
                return
        engine = build_standby_engine(row)
        with self.lock:
            old = self.standby
            self.standby = engine
            self.persistent = engine is not None
            if engine is not None:
                self.idle_since = None
        if old is not None:
            old.stop()

    def attach_source(self, stream_id, priority="Normal", klass="message", linein_gain="0"):
        source = MulticastRTPSource(priority=priority, klass=klass, instant_ready=self.persistent, linein_gain=linein_gain)
        with self.lock:
            if self.closing:
                return None
            previous = self.sources.pop(stream_id, None)
            self.sources[stream_id] = source
            self.idle_since = None
        if previous is not None:
            previous.close()
        return source

    def detach_source(self, stream_id):
        with self.lock:
            source = self.sources.pop(stream_id, None)
        if source is not None:
            source.close()

    def receive_audio(self, stream_id, chunk):
        pcm = coerce_endpoint_pcm_audio(chunk)
        if not pcm:
            return
        with self.lock:
            source = self.sources.get(stream_id)
        if source is not None:
            source.receive_audio(pcm)

    def register_broadcast(self, broadcast_id, priority, klass, metadata):
        """Record a broadcast that targets this endpoint so its standby action
        (stop / switch to emergency) stays in effect for the whole time the
        broadcast is active on the server — not just while its audio frames are
        streaming.

        Tracking keys off the broadcast's PRIORITY and is independent of the
        page/bell/message class (that class only picks the amplify-ducking
        value). The server's active-broadcast store is the source of truth for
        whether a broadcast is still in effect: the entry is dropped as soon as
        the store no longer lists it (expired, cancelled or otherwise cleared).
        Transient broadcasts that never appear in the store (e.g. live pages)
        fall away after a short grace window, so they only affect the background
        while their audio is actually playing."""
        broadcast_id = str(broadcast_id or "").strip()
        if not broadcast_id or not self.persistent:
            return
        meta = metadata or {}
        expires_at = sip_parse_datetime_value(meta.get("expires"))
        try:
            record = fetch_active_broadcast(broadcast_id)
        except Exception:
            record = None
        confirmed = isinstance(record, dict) and str(record.get("delivery") or "").strip().lower() not in {"expired", "cancelled"}
        with self.lock:
            existing = self.active_broadcasts.get(broadcast_id)
            self.active_broadcasts[broadcast_id] = {
                "priority": priority if priority in VALID_MESSAGE_PRIORITIES else "Normal",
                "klass": klass,
                "expires_at": expires_at,
                "registered_at": time.monotonic(),
                "confirmed": confirmed or bool(existing and existing.get("confirmed")),
            }
            self.idle_since = None
            self.active_check_at = 0.0
        if existing is None:
            log(f"multicast rtp standby track broadcast={broadcast_id} channel={self.key} "
                f"priority={priority} klass={klass} in_store={confirmed}")

    def current_active_broadcasts(self):
        """Return the messages currently in effect for this endpoint, using the
        server's active-broadcast store as the authority. A tracked broadcast is
        dropped once the store no longer lists it (with a short grace window
        right after it is registered to absorb dispatch/store write races), or
        once its own expiry time passes. The store is polled at most about once
        per second to keep the per-frame path cheap."""
        with self.lock:
            if not self.active_broadcasts:
                return []
            items = list(self.active_broadcasts.items())
        now_mono = time.monotonic()
        now_dt = datetime.now()
        do_check = now_mono >= self.active_check_at
        if do_check:
            self.active_check_at = now_mono + 1.0
        drop = []
        alive = []
        for bid, info in items:
            exp = info.get("expires_at")
            if exp is not None and now_dt >= exp:
                drop.append(bid)
                continue
            if do_check:
                try:
                    record = fetch_active_broadcast(bid)
                except Exception:
                    record = False
                if record is None:
                    grace = (now_mono - info.get("registered_at", now_mono)) < 15.0
                    if info.get("confirmed") or not grace:
                        drop.append(bid)
                        continue
                elif isinstance(record, dict):
                    delivery = str(record.get("delivery") or "").strip().lower()
                    if delivery in {"expired", "cancelled"}:
                        drop.append(bid)
                        continue
                    info["confirmed"] = True
            alive.append(info)
        if drop:
            with self.lock:
                for bid in drop:
                    self.active_broadcasts.pop(bid, None)
            log(f"multicast rtp standby untrack channel={self.key} broadcasts={drop}")
        return alive

    def stop_source(self, stream_id):
        with self.lock:
            source = self.sources.get(stream_id)
        if source is not None:
            source.close()

    def stop(self):
        self.stop_event.set()
        with self.lock:
            self.closing = True
            sources = list(self.sources.values())
            standby = self.standby
        for source in sources:
            source.close()
        if standby is not None:
            standby.stop()

    def compose_frame(self, standby, message_frames, in_effect, dominant_class, audio_msg_priority, msg_lifetime_priority):
        """Combine message audio with the standby background.

        Two independent controls decide what happens to the background:

          * The **standby message action** (keep / stop / switch-to-emergency,
            gated by ``standby_msg_priority``) applies for the WHOLE time a
            qualifying message is in effect on the server — during its audio and
            afterwards, until the message is no longer active. ``stop`` silences
            the background; ``emergency`` swaps it for the emergency streams.

          * The **mute-during-broadcast checkbox** (``mute_priority``) only
            applies while message audio is actually playing.

        Independently, the master amplify gain always applies, and while a
        broadcast is producing audio the background is ducked/muted by the
        matching amplify-on-<class> setting (message defaults to Mute).
        """
        has_audio = bool(message_frames)
        if standby is None or standby.mode != "rebroadcast":
            return mix_endpoint_pcm_frames(message_frames) if has_audio else MULTICAST_RTP_SILENCE_FRAME

        threshold = MESSAGE_PRIORITY_ORDER.get(standby.msg_priority, 2)
        action_triggered = msg_lifetime_priority is not None and msg_lifetime_priority >= threshold
        use_emergency = standby.msg_action == "emergency" and in_effect and action_triggered
        background = standby.next_frame("emergency" if use_emergency else "normal")

        gain = standby.amp.get("master", "0")
        muted = gain == "mute"
        stop_action = in_effect and standby.msg_action == "stop" and action_triggered
        silence_action = in_effect and standby.msg_action == "silence" and action_triggered
        if stop_action or silence_action:
            muted = True
        if has_audio and standby.mute_priority_enabled:
            mute_thr = MESSAGE_PRIORITY_ORDER.get(standby.mute_priority, 2)
            if audio_msg_priority is not None and audio_msg_priority >= mute_thr:
                muted = True
        if has_audio and not use_emergency:
            type_amp = standby.amp_for_class(dominant_class or "message")
            if type_amp == "mute":
                muted = True
            else:
                gain = multicast_rtp_combine_gain(gain, type_amp)

        background_out = MULTICAST_RTP_SILENCE_FRAME if muted else apply_gain_endpoint_pcm_frame(background, gain)
        if not has_audio:
            if stop_action:
                return None
            return background_out
        message_mix = mix_endpoint_pcm_frames(message_frames)
        if background_out == MULTICAST_RTP_SILENCE_FRAME:
            return message_mix
        return mix_endpoint_pcm_background_with_foreground(background_out, message_mix)

    def run(self):
        next_send = time.monotonic()
        try:
            while not self.stop_event.is_set():
                ready_sources = []
                finished_stream_ids = []
                message_frames = []
                audio_msg_priority = None
                msg_lifetime_priority = None
                best_audio_order = None
                dominant_class = None
                best_any_order = None
                best_any_class = None
                now = time.monotonic()
                with self.lock:
                    pending_row = self.pending_sender_row
                    restart_until = self.codec_restart_until
                in_codec_restart = False
                if pending_row is not None:
                    if now < restart_until:
                        in_codec_restart = True
                    else:
                        try:
                            new_sender = MulticastRTPSender(pending_row)
                        except Exception as exc:
                            log(f"multicast rtp codec restart error channel={self.key}: {exc}")
                            new_sender = None
                        if new_sender is not None:
                            old_sender = self.sender
                            self.sender = new_sender
                            try:
                                old_sender.close()
                            except Exception:
                                pass
                            log(f"multicast rtp codec restart applied channel={self.key} codec={new_sender.codec}")
                        with self.lock:
                            self.pending_sender_row = None
                            self.codec_restart_until = 0.0
                with self.lock:
                    source_items = list(self.sources.items())
                    standby = self.standby
                in_effect = bool(source_items)
                can_send = self.send_enabled is None or self.send_enabled.is_set()
                if source_items:
                    with self.lock:
                        self.idle_since = None
                    emergency_active = any(source.is_emergency() for _stream_id, source in source_items)
                    for stream_id, source in source_items:
                        if not can_send and not source.closed:
                            continue
                        discard = not can_send or (emergency_active and not source.is_emergency())
                        frame, finished = source.next_frame(discard=discard)
                        if frame is not None:
                            message_frames.append(frame)
                        order = MESSAGE_PRIORITY_ORDER.get(source.priority, 1)
                        if msg_lifetime_priority is None or order > msg_lifetime_priority:
                            msg_lifetime_priority = order
                        if frame is not None and (audio_msg_priority is None or order > audio_msg_priority):
                            audio_msg_priority = order
                        if best_any_order is None or order > best_any_order:
                            best_any_order = order
                            best_any_class = source.klass
                        if frame is not None and (best_audio_order is None or order > best_audio_order):
                            best_audio_order = order
                            dominant_class = source.klass
                        if source.note_preroll_frame():
                            ready_sources.append(stream_id)
                        if finished:
                            finished_stream_ids.append(stream_id)
                    if dominant_class is None:
                        dominant_class = best_any_class
                if standby is not None:
                    for info in self.current_active_broadcasts():
                        in_effect = True
                        order = MESSAGE_PRIORITY_ORDER.get(info.get("priority"), 1)
                        if msg_lifetime_priority is None or order > msg_lifetime_priority:
                            msg_lifetime_priority = order
                mixed_frame = self.compose_frame(
                    standby, message_frames, in_effect, dominant_class, audio_msg_priority, msg_lifetime_priority
                )
                if can_send and not in_codec_restart and mixed_frame is not None:
                    try:
                        self.sender.send_frame(mixed_frame)
                    except OSError as exc:
                        log(f"multicast rtp send error channel={self.key}: {exc}")
                elif can_send and not in_codec_restart:
                    try:
                        self.sender.suppress_frame()
                    except OSError as exc:
                        log(f"multicast rtp send error channel={self.key}: {exc}")
                for stream_id in ready_sources:
                    self.on_idle("ready", self.key, stream_id, self)
                if finished_stream_ids:
                    detached_stream_ids = []
                    with self.lock:
                        for stream_id in finished_stream_ids:
                            source = self.sources.get(stream_id)
                            if source is not None and source.closed:
                                self.sources.pop(stream_id, None)
                                detached_stream_ids.append(stream_id)
                    for stream_id in detached_stream_ids:
                        self.on_idle("finished", self.key, stream_id, self)
                if standby is None:
                    with self.lock:
                        if not self.sources:
                            if self.idle_since is None:
                                self.idle_since = now
                            elif now - self.idle_since >= MULTICAST_RTP_IDLE_SECONDS:
                                self.closing = True
                    if self.closing:
                        break
                next_send += MULTICAST_RTP_FRAME_MS / 1000.0
                sleep_for = next_send - time.monotonic()
                if sleep_for > 0:
                    time.sleep(sleep_for)
                else:
                    next_send = time.monotonic()
        finally:
            with self.lock:
                self.closing = True
                standby = self.standby
            try:
                self.sender.close()
            finally:
                if standby is not None:
                    standby.stop()
                self.on_idle("close", self.key, None, self)


class MulticastRTPStreamState:
    def __init__(self, stream_id):
        self.stream_id = stream_id
        self.lock = threading.Lock()
        self.sources = []
        self.ready_keys = set()

    def add_source(self, channel_key, source):
        with self.lock:
            self.sources.append((channel_key, source))

    def receive_audio(self, chunk):
        pcm = coerce_endpoint_pcm_audio(chunk)
        if not pcm:
            return
        with self.lock:
            sources = [source for _channel_key, source in self.sources]
        for source in sources:
            source.receive_audio(pcm)

    def mark_source_ready(self, channel_key):
        with self.lock:
            if channel_key in self.ready_keys:
                return
            self.ready_keys.add(channel_key)
            all_ready = len(self.ready_keys) >= len(self.sources)
        if all_ready:
            mark_ready(MULTICAST_RTP_MODULE, self.stream_id)

    def close(self):
        with self.lock:
            sources = list(self.sources)
            self.sources.clear()
        for _channel_key, source in sources:
            source.close()


IGMP_MEMBERSHIP_REPORT_INTERVAL = 60.0


def igmp_checksum(payload):
    data = bytes(payload or b"")
    if len(data) % 2:
        data += b"\x00"
    total = 0
    for offset in range(0, len(data), 2):
        total += (data[offset] << 8) | data[offset + 1]
        total = (total & 0xffff) + (total >> 16)
    return (~total) & 0xffff


class MulticastIGMPReporter:
    """Best-effort explicit IGMPv2 reports in addition to kernel membership.

    Linux already reports joins, answers querier requests, and sends a leave
    when IP_DROP_MEMBERSHIP is used.  This reporter also sends periodic
    unsolicited reports for switches whose multicast tables age aggressively.
    Raw sockets may be unavailable in restricted containers; in that case the
    kernel membership remains active and the failure is logged once.
    """
    def __init__(self, group, endpoint_id):
        self.group = str(group)
        self.endpoint_id = str(endpoint_id or "")
        self.stop_event = threading.Event()
        self.sock = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()

    def _open(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_IGMP)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        if hasattr(socket, "IP_OPTIONS"):
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_OPTIONS, b"\x94\x04\x00\x00")
            except OSError:
                pass
        interface = default_ipv4_multicast_interface()
        if interface:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(interface))
        return sock

    def _send(self, message_type, destination):
        group_bytes = socket.inet_aton(self.group)
        header = struct.pack("!BBH4s", message_type, 0, 0, group_bytes)
        packet = struct.pack("!BBH4s", message_type, 0, igmp_checksum(header), group_bytes)
        self.sock.sendto(packet, (destination, 0))

    def _run(self):
        try:
            self.sock = self._open()
            while not self.stop_event.is_set():
                self._send(0x16, self.group)
                if self.stop_event.wait(IGMP_MEMBERSHIP_REPORT_INTERVAL):
                    break
        except (OSError, PermissionError) as exc:
            log(f"multicast rtp input explicit IGMP unavailable endpoint={self.endpoint_id} group={self.group}: {exc}")
        finally:
            if self.stop_event.is_set() and self.sock is not None:
                try:
                    self.sock.close()
                except OSError:
                    pass
                self.sock = None

    def stop(self):
        self.stop_event.set()
        sock = self.sock
        if sock is not None:
            try:
                self._send(0x17, "224.0.0.2")
                log(f"multicast rtp input IGMP leave endpoint={self.endpoint_id} group={self.group}")
            except OSError as exc:
                log(f"multicast rtp input IGMP leave failed endpoint={self.endpoint_id} group={self.group}: {exc}")
            try:
                sock.close()
            except OSError:
                pass
            self.sock = None


class MulticastRTPInputWorker:
    """Receive one multicast RTP source and expose it as a line-in page."""
    def __init__(self, row):
        self.row = dict(row)
        self.stop_event = threading.Event()
        self.sessions = {}
        self.decoder_state = None
        self.codec = None
        self.codec_hint = self._configured_codec_hint()
        self.pcm_buffer = bytearray()
        self.last_packet = 0.0
        self.started_at = 0.0
        self.reported_packet = False
        self.reported_payload_types = set()
        self.igmp_reporter = None
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def _configured_codec_hint(self):
        """Use the matching output codec as SDP-like metadata when present.

        Dynamic RTP payload types do not identify their codec on the wire.
        Matching a configured output is therefore the only unambiguous way to
        auto-detect all of this module's dynamic PCM formats without adding a
        codec field to the Receive form.
        """
        try:
            matches = sip_query_all(
                f"SELECT codec FROM `{MULTICAST_RTP_TABLE}` WHERE direction='output' AND address=%s AND port=%s LIMIT 1",
                (self.row.get("address"), self.row.get("port")),
            )
            if matches:
                return multicast_rtp_clean_codec(matches[0].get("codec"))
        except Exception:
            pass
        return None

    def stop(self):
        self.stop_event.set()

    def _stop_sessions(self):
        sessions, self.sessions = self.sessions, {}
        self.started_at = 0.0
        for session in sessions.values():
            try: session.finish_page()
            except Exception: session.stop()

    def _start_sessions(self):
        if self.sessions:
            return
        try: recipients = json.loads(self.row.get("recipients") or "[]")
        except Exception: recipients = []
        from livepaged import WebLivePageSession
        for group in recipients:
            try:
                session = WebLivePageSession("127.0.0.1", 0, group_id=str(group), sender=str(self.row.get("name") or "Multicast RTP"), source_codec=configured_internal_streaming_codec())
                session.skip_page_tones = True
                session.skip_post_tones = True
                session.broadcast_name = str(self.row.get("broadcast_name") or "").strip() or "Broadcast"
                session.broadcast_type = "Multicast Line-in"
                session.preflight()
                session.enable_livepage_tracking()
                self.sessions[str(group)] = session
            except Exception as exc:
                log(f"multicast rtp input page start failed endpoint={self.row.get('id')} group={group}: {exc}")
        if self.sessions:
            self.started_at = time.monotonic()

    @staticmethod
    def _payload(packet):
        if len(packet) < 12 or packet[0] >> 6 != 2:
            return None, None
        count = packet[0] & 0x0f
        offset = 12 + count * 4
        if packet[0] & 0x10:
            if len(packet) < offset + 4: return None, None
            offset += 4 + struct.unpack("!H", packet[offset + 2:offset + 4])[0] * 4
        if offset > len(packet): return None, None
        padding = packet[-1] if packet[0] & 0x20 else 0
        end = len(packet) - padding if padding <= len(packet) - offset else len(packet)
        return packet[1] & 0x7f, packet[offset:end]

    def _decode(self, payload_type, payload):
        codec = MULTICAST_RTP_PT_TO_CODEC.get(payload_type)
        if codec is None and payload_type == 96:
            codec = self.codec_hint or ("G726-32" if len(payload) <= 160 else "S16LE48")
        if codec is None:
            if payload_type not in self.reported_payload_types:
                self.reported_payload_types.add(payload_type)
                log(f"multicast rtp input unsupported payload endpoint={self.row.get('id')} payload_type={payload_type}")
            return b""
        if codec != self.codec:
            self.codec, self.decoder_state = codec, None
            self.pcm_buffer.clear()
            log(f"multicast rtp input codec endpoint={self.row.get('id')} payload_type={payload_type} codec={codec}")
        if codec in MULTICAST_RTP_PCM_FORMATS:
            pcm = decode_multicast_pcm_payload(codec, payload)
        else:
            pcm, self.decoder_state = decode_edge_rtp_payload(codec, payload, decoder_state=self.decoder_state)
        return bytes(pcm or b"")

    def run(self):
        sock = None
        try:
            address = multicast_rtp_normalize_address(self.row.get("address"))
            port = multicast_rtp_clean_port(self.row.get("port"))
            ip = ipaddress.ip_address(address)
            family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
            sock = socket.socket(family, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
            except OSError:
                pass
            sock.bind(("" if family == socket.AF_INET else "::", port))
            if family == socket.AF_INET:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, struct.pack("4s4s", socket.inet_aton(address), socket.inet_aton("0.0.0.0")))
                self.igmp_reporter = MulticastIGMPReporter(address, self.row.get("id"))
                self.igmp_reporter.start()
            else:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_JOIN_GROUP, socket.inet_pton(socket.AF_INET6, address) + struct.pack("@I", 0))
            sock.settimeout(0.2)
            log(f"multicast rtp input listening endpoint={self.row.get('id')} address={address} port={port}")
            try: allowed = set(json.loads(self.row.get("source_ips") or "[]"))
            except Exception: allowed = set()
            while not self.stop_event.is_set():
                try: packet, peer = sock.recvfrom(65535)
                except socket.timeout:
                    if self.sessions and self.last_packet and time.monotonic() - self.last_packet > 1.0: self._stop_sessions()
                    continue
                if allowed and str(peer[0]).split("%", 1)[0] not in allowed: continue
                payload_type, payload = self._payload(packet)
                if payload is None: continue
                pcm = self._decode(payload_type, payload)
                if not pcm: continue
                self.last_packet = time.monotonic()
                if not self.reported_packet:
                    self.reported_packet = True
                    log(f"multicast rtp input receiving endpoint={self.row.get('id')} source={peer[0]} payload_type={payload_type}")
                self._start_sessions()
                self.pcm_buffer.extend(pcm)
                if len(self.pcm_buffer) > ENDPOINT_PCM_FRAME_BYTES * STANDBY_BUFFER_FRAMES:
                    keep = ENDPOINT_PCM_FRAME_BYTES * STANDBY_BUFFER_FRAMES
                    del self.pcm_buffer[:len(self.pcm_buffer) - keep]
                while len(self.pcm_buffer) >= ENDPOINT_PCM_FRAME_BYTES:
                    frame = bytes(self.pcm_buffer[:ENDPOINT_PCM_FRAME_BYTES]); del self.pcm_buffer[:ENDPOINT_PCM_FRAME_BYTES]
                    ulaw = endpoint_pcm_to_ulaw(frame)
                    for session in list(self.sessions.values()): session.forward_linein_source_pcm(frame, ulaw)
                limit = max(0, int(self.row.get("maximum_duration") or 0))
                if limit and self.started_at and time.monotonic() - self.started_at >= limit:
                    self._stop_sessions()
                    self.last_packet = 0.0
        except Exception as exc:
            log(f"multicast rtp input stopped endpoint={self.row.get('id')}: {exc}")
        finally:
            self._stop_sessions()
            if self.igmp_reporter is not None:
                self.igmp_reporter.stop()
                self.igmp_reporter = None
            if sock is not None:
                if sock.family == socket.AF_INET:
                    try:
                        sock.setsockopt(socket.IPPROTO_IP, socket.IP_DROP_MEMBERSHIP, struct.pack("4s4s", socket.inet_aton(str(self.row.get("address"))), socket.inet_aton("0.0.0.0")))
                    except OSError:
                        pass
                sock.close()


class BuiltinMulticastRTPModule:
    def __init__(self):
        self.lock = threading.Lock()
        self.streams = {}
        self.channels = {}
        self.input_workers = {}
        self.reconcile_stop = threading.Event()
        self.reconcile_thread = threading.Thread(target=self._reconcile_loop, daemon=True)
        self.reconcile_thread.start()

    def _reconcile_loop(self):
        while not self.reconcile_stop.is_set():
            self.reconcile_standby()
            self.reconcile_stop.wait(5.0)

    def reconcile_standby(self):
        """Ensure persistent standby broadcasters exist for every multicast
        endpoint whose 'On standby' behaviour is rebroadcast/silence, refresh
        their configuration, and tear down standby for endpoints that no longer
        want it. Safe to call from any thread/process with DB access."""
        try:
            rows = multicast_rtp_rows()
        except Exception as exc:
            log(f"multicast rtp standby reconcile query error: {exc}")
            return
        input_rows = {str(row.get("id")): row for row in rows if str(row.get("direction") or "output").lower() == "input"}
        with self.lock:
            current_inputs = dict(self.input_workers)
        for row_id, worker in current_inputs.items():
            row = input_rows.get(row_id)
            if row is None or not worker.thread.is_alive() or json.dumps(row, sort_keys=True, default=str) != json.dumps(worker.row, sort_keys=True, default=str):
                worker.stop()
                with self.lock: self.input_workers.pop(row_id, None)
        for row_id, row in input_rows.items():
            with self.lock: exists = row_id in self.input_workers
            if not exists:
                worker = MulticastRTPInputWorker(row)
                with self.lock: self.input_workers[row_id] = worker
        wanted = {}
        for row in rows:
            if str(row.get("direction") or "output").lower() != "output":
                continue
            if standby_config_key(row) is not None:
                wanted[str(row.get("id") or "")] = row
        for channel_key, row in wanted.items():
            try:
                channel = self.ensure_channel(row)
                channel.update_config(row)
            except Exception as exc:
                log(f"multicast rtp standby start error channel={channel_key}: {exc}")
        with self.lock:
            channels = dict(self.channels)
        for channel_key, channel in channels.items():
            if channel_key not in wanted and getattr(channel, "persistent", False):
                try:
                    channel.update_config({"standby_mode": "stop"})
                except Exception as exc:
                    log(f"multicast rtp standby stop error channel={channel_key}: {exc}")

    def get_endpoint_status(self):
        return get_multicast_rtp_endpoint_status()

    def endpoint_streaming(self, row_id):
        with self.lock:
            channel = self.channels.get(str(row_id))
        return bool(channel and not channel.closing and channel.is_streaming_audio())

    def handle_channel_event(self, action, channel_key, stream_id, channel):
        if action == "ready" and stream_id is not None:
            with self.lock:
                state = self.streams.get(stream_id)
            if state is not None:
                state.mark_source_ready(channel_key)
            return
        if action == "close":
            with self.lock:
                if self.channels.get(channel_key) is channel:
                    self.channels.pop(channel_key, None)

    def ensure_channel(self, row):
        channel_key = str(row.get("id") or "")
        with self.lock:
            channel = self.channels.get(channel_key)
            if channel is None or channel.closing:
                channel = MulticastRTPEndpointChannel(row, self.handle_channel_event)
                self.channels[channel_key] = channel
                return channel
        channel.update_config(row)
        return channel

    def handle_dispatch(self, action, stream_id, msg_id, sub_targets, metadata=None):
        if action not in {"prepare_audio", "prepare_livepage"}:
            return
        rows = multicast_rtp_rows_for_targets(sub_targets)
        if not rows:
            mark_ready(MULTICAST_RTP_MODULE, stream_id)
            return
        state = MulticastRTPStreamState(stream_id)
        priority = multicast_priority_value(metadata)
        klass = multicast_broadcast_class(action, metadata, msg_id)
        for row in rows:
            source = None
            for _attempt in range(3):
                channel = self.ensure_channel(row)
                source = channel.attach_source(stream_id, priority=priority, klass=klass, linein_gain="0")
                if source is not None:
                    break
                with self.lock:
                    if self.channels.get(channel.key) is channel:
                        self.channels.pop(channel.key, None)
            if source is None:
                log(f"multicast rtp attach failed stream={stream_id} channel={row.get('id')}")
                continue
            channel.register_broadcast(msg_id, priority, klass, metadata)
            state.add_source(channel.key, source)
        with self.lock:
            previous = self.streams.pop(stream_id, None)
            self.streams[stream_id] = state
        if previous is not None:
            try:
                previous.close()
            except Exception as exc:
                log(f"multicast rtp stream replace error stream={stream_id}: {exc}")
        if not state.sources:
            mark_ready(MULTICAST_RTP_MODULE, stream_id)

    def receive_audio(self, chunk, stream_id):
        with self.lock:
            state = self.streams.get(stream_id)
        if state is None:
            return
        state.receive_audio(chunk)

    def end_stream(self, stream_id):
        with self.lock:
            state = self.streams.pop(stream_id, None)
        if state is None:
            return
        state.close()

    def shutdown(self):
        self.reconcile_stop.set()
        with self.lock:
            states = list(self.streams.values())
            self.streams.clear()
            channels = list(self.channels.values())
            self.channels.clear()
            input_workers = list(self.input_workers.values())
            self.input_workers.clear()
        for state in states:
            try:
                state.close()
            except Exception:
                pass
        for channel in channels:
            try:
                channel.stop()
            except Exception:
                pass
        for worker in input_workers:
            worker.stop()


def http_request_headers_rows_html(headers):
    rows_html = []
    safe_headers = list(headers or [])
    if not safe_headers:
        safe_headers = [{"name": "", "value": ""}]
    for idx, header in enumerate(safe_headers):
        uid = f"hdrval_init_{idx}"
        rows_html.append(
            f"""<div class="http-header-row" style="display:grid;grid-template-columns:minmax(0,1fr) minmax(0,2fr) auto;gap:10px;align-items:end">
<div class="row"><label>Header Name</label><input class="control" name="header_name" value="{h(header.get("name"))}" placeholder="ex: Content-Type"></div>
<div class="row"><label>Header Value</label><div class="http-var-wrap"><input class="control" id="{uid}" name="header_value" value="{h(header.get("value"))}" placeholder="ex: application/json"><button type="button" class="http-var-badge" onclick="openHttpVarPicker('{uid}')" title="Insert Variable">&#36;&#123;x&#125;</button></div></div>
<button class="danger" type="button" onclick="removeHttpHeaderRow(this)">Remove</button>
</div>"""
        )
    return "".join(rows_html)


def http_request_status_field(selected):
    options = "".join(
        f'<option value="{mode}"{" selected" if selected == mode else ""}>{label}</option>'
        for mode, label in HTTP_REQUEST_STATUS_MODES.items()
    )
    return (
        '<div class="row"><label for="httpStatusCheck">Status Check</label>'
        f'<select class="control short-control" id="httpStatusCheck" name="status_check">{options}</select></div>'
    )


def http_request_template_form_html(template, template_id, name, status_check, values, error, submit_label):
    fields = []
    for key, field in template["fields"].items():
        control_id = f"template_{key}"
        value = values[key]
        required = " required" if field["required"] else ""
        control_attrs = f'class="control" id="{control_id}" name="{control_id}"{required}'
        if field["type"] == "select":
            options = ['<option value="">Select an option</option>']
            options.extend(
                f'<option value="{h(option)}"{" selected" if option == value else ""}>{h(label)}</option>'
                for option, label in field["options"].items()
            )
            control = f'<select {control_attrs}>{"".join(options)}</select>'
        elif field["type"] == "textarea":
            control = f'<textarea {control_attrs} maxlength="{HTTP_REQUEST_TEMPLATE_MAX_FIELD_LENGTH}">{h(value)}</textarea>'
        else:
            attrs = 'type="text" inputmode="decimal"' if field["type"] == "number" else f'type="{field["type"]}"'
            control = f'<input {control_attrs} {attrs} maxlength="{HTTP_REQUEST_TEMPLATE_MAX_FIELD_LENGTH}" value="{h(value)}">'
        fields.append(f'<div class="row"><label for="{control_id}">{h(field["label"])}</label>{control}</div>')

    error_html = f'<div class="error">{h(error)}</div>' if error else ""
    description = f'<p class="meta">{h(template["description"])}</p>' if template["description"] else ""
    status_field = "" if "status_check" in template["request"] else http_request_status_field(status_check)
    return f"""{error_html}<form method="post" class="grid form-surface">
<input type="hidden" name="template_id" value="{h(template_id)}">
<h2>{h(template["title"])}</h2>{description}
<div class="row"><label for="httpTemplateName">Name</label><input class="control" id="httpTemplateName" name="name" maxlength="255" value="{h(name)}" required></div>
{"".join(fields)}
{status_field}
<button class="button" type="submit">{h(submit_label)}</button>
</form>"""


def http_request_form_html(values, error, submit_label):
    range_start = str(values.get("multicast_range_start") or "")
    range_end = str(values.get("multicast_range_end") or "")
    addresses = f"{range_start} - {range_end}" if range_start and range_end and range_start != range_end else range_start or range_end
    error_html = f'<div class="error">{h(error)}</div>' if error else ""
    method = values.get("method") or "POST"
    auth_type = values.get("auth_type") or "none"
    method_options = "".join(
        f'<option value="{h(item)}"{" selected" if method == item else ""}>{h(item)}</option>'
        for item in HTTP_REQUEST_METHODS
    )
    auth_options = "".join(
        f'<option value="{h(item)}"{" selected" if auth_type == item else ""}>{h(item.title() if item != "apikey" else "API Key")}</option>'
        for item in ("none", "basic", "digest", "apikey")
    )
    headers_html = http_request_headers_rows_html(values.get("headers"))
    codec_options = "".join(
        f'<option value="{h(codec)}"{" selected" if values.get("multicast_codec") == codec else ""}>{h(label)}</option>'
        for codec, label in MULTICAST_RTP_CODEC_OPTIONS
    )
    mode_options = "".join(
        f'<option value="{h(mode)}"{" selected" if values.get("simultaneous_mode") == mode else ""}>{h(label)}</option>'
        for mode, label in HTTP_REQUEST_SIMULTANEOUS_MODES.items()
    )
    return f"""{error_html}<form method="post" class="grid form-surface" id="httpRequestForm">
<div class="row"><label>Name <span style="color:#C62828">*</span></label><input class="control" name="name" value="{h(values.get("name"))}" required></div>
<div class="row"><label>HTTP Method</label><select class="control short-control" name="method">{method_options}</select></div>
<div class="row"><label>URL <span style="color:#C62828">*</span></label><div class="http-var-wrap"><input class="control" id="httpUrl" name="url" value="{h(values.get("url"))}" placeholder="ex: https://api.example.com/sendmsg/${{shortmessage}}/${{longmessage}}" required><button type="button" class="http-var-badge" onclick="openHttpVarPicker('httpUrl')" title="Insert Variable">&#36;&#123;x&#125;</button></div></div>
{http_request_status_field(values.get("status_check"))}
<div id="httpMulticastFields" style="display:none;gap:14px">
<div class="row"><label for="httpAudioStopUrl">Audio stop URL</label><div class="http-var-wrap"><input class="control" id="httpAudioStopUrl" name="audio_stop_url" value="{h(values.get("audio_stop_url"))}" placeholder="None"><button type="button" class="http-var-badge" onclick="openHttpVarPicker('httpAudioStopUrl')" title="Insert Variable">&#36;&#123;x&#125;</button></div></div>
<div class="row"><label for="httpMulticastCodec">Multicast Codec</label><select class="control" id="httpMulticastCodec" name="multicast_codec">{codec_options}</select></div>
<div class="row"><label for="httpMulticastAddresses">Multicast address or range</label><input class="control" id="httpMulticastAddresses" name="multicast_addresses" value="{h(addresses)}" placeholder="239.255.0.1 or 239.255.0.1 - 239.255.0.10"></div>
<div class="row"><label>Port Range</label><div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px"><input class="control short-control" type="number" min="1" max="65535" name="multicast_port_start" aria-label="First UDP port" value="{h(values.get("multicast_port_start"))}"><span>to</span><input class="control short-control" type="number" min="1" max="65535" name="multicast_port_end" aria-label="Last UDP port" value="{h(values.get("multicast_port_end"))}"></div></div>
<div class="row"><label for="httpRtpStartDelay">RTP start delay (ms)</label><input class="control short-control" id="httpRtpStartDelay" name="multicast_start_delay_ms" type="number" min="0" max="{HTTP_REQUEST_MULTICAST_MAX_DELAY_MS}" value="{h(values.get("multicast_start_delay_ms"))}"></div>
<div class="row"><label for="httpSimultaneousMode">Simultaneous Broadcast Mode</label><select class="control" id="httpSimultaneousMode" name="simultaneous_mode">{mode_options}</select></div>
</div>
<div class="row"><label>Body</label><div class="http-var-wrap http-var-wrap-long"><textarea class="control" id="httpBody" name="body" rows="6">{h(values.get("body"))}</textarea><button type="button" class="http-var-badge" onclick="openHttpVarPicker('httpBody')" title="Insert Variable">&#36;&#123;x&#125;</button></div></div>
<div class="row"><label>Authentication</label><select class="control short-control" id="httpAuthType" name="auth_type">{auth_options}</select></div>
<div id="httpAuthUserFields" style="display:none;gap:14px">
<div class="row"><label>Username</label><input class="control" name="auth_username" value="{h(values.get("auth_username"))}"></div>
<div class="row"><label>Password</label><input class="control" type="password" name="auth_password" value="{h(values.get("auth_password"))}"></div>
</div>
<div id="httpAuthApiKeyFields" style="display:none;gap:14px">
<div class="row"><label>Header Name</label><input class="control" name="auth_header_name" value="{h(values.get("auth_header_name"))}" placeholder="ex: X-API-Key"></div>
<div class="row"><label>Header Value</label><div class="http-var-wrap"><input class="control" id="httpAuthHeaderValue" name="auth_header_value" value="{h(values.get("auth_header_value"))}"><button type="button" class="http-var-badge" onclick="openHttpVarPicker('httpAuthHeaderValue')" title="Insert Variable">&#36;&#123;x&#125;</button></div></div>
</div>
<details class="advanced" open><summary>Headers</summary><div class="advanced-body">
<div id="httpHeaderRows" style="display:grid;gap:10px">{headers_html}</div>
<button class="button" type="button" id="addHttpHeaderRow">Add Header</button>
</div></details>
<div class="row"><label>Timeout (seconds)</label><input class="control short-control" type="number" name="timeout" value="{h(values.get("timeout") or HTTP_REQUEST_DEFAULT_TIMEOUT)}" min="1" max="600" required></div>
<div class="row"><label style="display:flex;align-items:center;gap:8px;cursor:pointer"><input type="checkbox" name="skip_audio_only" value="1"{" checked" if values.get("include_audio_only") == "0" else ""} style="width:16px;height:16px;margin:0;cursor:pointer"> Don't send audio only broadcasts</label></div>
<button class="button" type="submit">{h(submit_label)}</button>
</form>
<div id="httpVarBackdrop" class="http-var-modal-backdrop" onclick="closeHttpVarPicker()"></div>
<div id="httpVarModal" class="http-var-modal" role="dialog" aria-modal="true">
<div class="http-var-modal-header">
<h2 id="httpVarTitle">Insert Variable</h2>
<div class="http-var-modal-header-actions">
<button type="button" id="httpVarBack" class="http-var-modal-back" onclick="httpVarShowList()">Back</button>
<button type="button" class="http-var-modal-close" onclick="closeHttpVarPicker()" aria-label="Close">&times;</button>
</div>
</div>
<div class="http-var-modal-body">
<div id="httpVarList" class="http-var-list">
<button type="button" class="http-var-choice" onclick="httpVarWizard('shortmessage')">Short Message</button>
<button type="button" class="http-var-choice" onclick="httpVarWizard('longmessage')">Long Message</button>
<button type="button" class="http-var-choice" onclick="httpVarInsert('${{fontname}}')">Font Name</button>
<button type="button" class="http-var-choice" onclick="httpVarInsert('${{color}}')">Color</button>
<button type="button" class="http-var-choice" onclick="httpVarWizard('date')">Date</button>
<button type="button" class="http-var-choice" onclick="httpVarWizard('datetime')">Date + Time</button>
<button type="button" class="http-var-choice" onclick="httpVarWizard('time')">Time</button>
<button type="button" class="http-var-choice" onclick="httpVarWizard('sender')">Sender</button>
<button type="button" class="http-var-choice" onclick="httpVarInsert('${{productname}}')">Product Name</button>
<button type="button" class="http-var-choice" onclick="httpVarInsert('${{hasaudio}}')">Has Audio (true/false)</button>
<button type="button" class="http-var-choice" onclick="httpVarInsert('${{hasvisual}}')">Has Visual (true/false)</button>
<button type="button" class="http-var-choice" onclick="httpVarInsert('${{if:hasaudio}}${{endif}}', 8)">If Has Audio</button>
<button type="button" class="http-var-choice" onclick="httpVarInsert('${{if:hasvisual}}${{endif}}', 8)">If Has Visual</button>
<button type="button" class="http-var-choice" onclick="httpVarInsert('${{multicastip}}')">Multicast RTP IP</button>
<button type="button" class="http-var-choice" onclick="httpVarInsert('${{multicastport}}')">Multicast RTP Port</button>
<button type="button" class="http-var-choice" onclick="httpVarWizard('messagespecific')">Message Specific</button>
</div>
<div id="httpVarWizardMessagespecific" class="http-var-wizard">
<div class="http-var-row"><label>Manufacturer / brand (optional)</label><input class="control" id="httpVsBrand" placeholder="Leave blank for HTTP Requests"></div>
<div class="http-var-row"><label>Variable name</label><input class="control" id="httpVsName" placeholder="Room number"></div>
<div class="http-var-row"><label>Data type</label><select class="control" id="httpVsType" onchange="syncHttpVsOptions()"><option value="txt">Text</option><option value="num">Numbers only</option><option value="abc">Letters only</option><option value="range">Range</option><option value="dropdown">Dropdown</option></select></div>
<div id="httpVsRange" style="display:none;grid-template-columns:1fr 1fr;gap:12px"><div class="http-var-row"><label>Minimum</label><input class="control" type="number" id="httpVsMin" value="1"></div><div class="http-var-row"><label>Maximum</label><input class="control" type="number" id="httpVsMax" value="100"></div></div>
<div class="http-var-row" id="httpVsDropdown" style="display:none"><label>Dropdown selections</label>
<div style="display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr) auto;gap:8px;margin-bottom:6px;font-size:.88em;color:#666"><span>Value sent</span><span>Friendly name</span><span></span></div>
<div id="httpVsChoiceRows" style="display:grid;gap:8px"></div>
<button type="button" class="button" style="margin-top:8px" onclick="addHttpVsChoiceRow()">+ Add selection</button></div>
<div class="http-var-row"><label>Default value (optional)</label><input class="control" id="httpVsDefault" placeholder="Shown in gray on messages"></div>
<button type="button" class="button" onclick="httpVarInsertMessageSpecific()">Insert Variable</button>
</div>
<div id="httpVarWizardShortmessage" class="http-var-wizard">
<div class="http-var-row"><label>Choose a space format</label>
<div class="http-var-option-list">
<button type="button" class="http-var-option" onclick="httpVarInsert('${{shortmessage:%20}}')"><strong>%20</strong><span>RFC 3986 space encoding (recommended)</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsert('${{shortmessage:_}}')"><strong>_</strong><span>Insert a underscore in place of spaces</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsert('${{shortmessage:+}}')"><strong>+</strong><span>Insert a plus in place of spaces</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsert('${{shortmessage:nospace}}')"><strong>Omit spaces</strong><span>Remove spaces and send words clustered together</span></button>
</div></div>
</div>
<div id="httpVarWizardLongmessage" class="http-var-wizard">
<div class="http-var-row"><label>Choose a space format</label>
<label><input type="checkbox" id="httpVarFilterMarkdown"> Filter Markdown</label>
<div class="http-var-option-list">
<button type="button" class="http-var-option" onclick="httpVarInsertLongMessage('%20')"><strong>%20</strong><span>RFC 3986 space encoding (recommended)</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsertLongMessage('_')"><strong>_</strong><span>Insert a underscore in place of spaces</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsertLongMessage('+')"><strong>+</strong><span>Insert a plus in place of spaces</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsertLongMessage('nospace')"><strong>Omit spaces</strong><span>Remove spaces and send words clustered together</span></button>
</div></div>
</div>
<div id="httpVarWizardDate" class="http-var-wizard">
<div class="http-var-row"><label>Choose a date format</label>
<div class="http-var-option-list">
<button type="button" class="http-var-option" onclick="httpVarInsert('${{date}}')"><strong>Default</strong><span>06/22/2026</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsert('${{date:MM/DD/YYYY}}')"><strong>US Long</strong><span>06/22/2026</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsert('${{date:MM/DD/YY}}')"><strong>US Short</strong><span>06/22/26</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsert('${{date:YYYY-MM-DD}}')"><strong>ISO</strong><span>2026-06-22</span></button>
</div></div>
</div>
<div id="httpVarWizardDatetime" class="http-var-wizard">
<div class="http-var-row"><label>Choose a date and time format</label>
<div class="http-var-option-list">
<button type="button" class="http-var-option" onclick="httpVarInsert('${{date+time}}')"><strong>Default</strong><span>06/22/2026 03:04 PM</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsert('${{date+time:MM/DD/YYYY hh:mm A}}')"><strong>US 12-Hour</strong><span>06/22/2026 03:04 PM</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsert('${{date+time:MM/DD/YYYY HH:mm:ss}}')"><strong>US 24-Hour With Seconds</strong><span>06/22/2026 15:04:05</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsert('${{date+time:YYYY-MM-DD HH:mm:ss}}')"><strong>ISO</strong><span>2026-06-22 15:04:05</span></button>
</div></div>
</div>
<div id="httpVarWizardTime" class="http-var-wizard">
<div class="http-var-row"><label>Choose a time format</label>
<div class="http-var-option-list">
<button type="button" class="http-var-option" onclick="httpVarInsert('${{time}}')"><strong>Default</strong><span>03:04 PM</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsert('${{time:hh:mm A}}')"><strong>12-Hour</strong><span>03:04 PM</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsert('${{time:hh:mm:ss A}}')"><strong>12-Hour With Seconds</strong><span>03:04:05 PM</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsert('${{time:HH:mm}}')"><strong>24-Hour</strong><span>15:04</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsert('${{time:HH:mm:ss}}')"><strong>24-Hour With Seconds</strong><span>15:04:05</span></button>
</div></div>
</div>
<div id="httpVarWizardSender" class="http-var-wizard">
<div class="http-var-row"><label>Choose sender information</label>
<div class="http-var-option-list">
<button type="button" class="http-var-option" onclick="httpVarInsert('${{sender}}')"><strong>Default</strong><span>Name and number when available</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsert('${{sender:[CNAM] [CID]}}')"><strong>Name + Number</strong><span>Caller name followed by caller ID number</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsert('${{sender:[CNAM]}}')"><strong>Name Only</strong><span>Caller or sender name only</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsert('${{sender:[CID]}}')"><strong>Number Only</strong><span>Caller ID number only</span></button>
<button type="button" class="http-var-option" onclick="httpVarInsert('${{sender:[USERNAME]}}')"><strong>Username Only</strong><span>Web or API username only</span></button>
</div></div>
</div>
</div>
</div>
<style>
.http-var-wrap {{ position: relative; }}
.http-var-wrap .control {{ padding-right: 42px; }}
.http-var-badge {{ position: absolute; top: 50%; right: 10px; transform: translateY(-50%); width: 24px; height: 24px; border: none; border-radius: 0; background: transparent; color: rgba(25, 118, 210, 0.78); font-size: 0.95em; font-weight: 700; font-family: "Times New Roman", serif; cursor: pointer; display: flex; align-items: center; justify-content: center; padding: 0; z-index: 2; pointer-events: auto; }}
.http-var-badge:hover {{ background: transparent; color: rgba(25, 118, 210, 1); }}
.http-var-wrap-long .http-var-badge {{ top: auto; bottom: 10px; right: 10px; transform: none; }}
.http-var-modal-backdrop {{ display: none; position: fixed; inset: 0; background: rgba(0, 0, 0, 0.45); z-index: 1600; }}
.http-var-modal-backdrop.open {{ display: block; }}
.http-var-modal {{ display: none; position: fixed; top: 50%; left: 50%; transform: translate(-50%, -50%); width: min(760px, calc(100vw - 32px)); max-height: calc(100vh - 40px); overflow-y: auto; background: #FFF; border-radius: 14px; box-shadow: 0 18px 50px rgba(0, 0, 0, 0.28); z-index: 1650; font-family: var(--ops-ui-font, "Tahoma", sans-serif); }}
.http-var-modal.open {{ display: block; }}
.http-var-modal-header {{ display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 18px 20px; border-bottom: 1px solid #EEE; }}
.http-var-modal-header h2 {{ margin: 0; font-size: 1.2em; font-weight: 500; }}
.http-var-modal-header-actions {{ display: flex; align-items: center; gap: 8px; }}
.http-var-modal-close, .http-var-modal-back {{ border: none; background: transparent; color: #666; font-size: 1.4em; cursor: pointer; line-height: 1; padding: 4px 6px; }}
.http-var-modal-close:hover, .http-var-modal-back:hover {{ background: transparent; color: #111; }}
.http-var-modal-back {{ display: none; font-size: 0.95em; font-weight: 600; }}
.http-var-modal-back.visible {{ display: inline-flex; align-items: center; }}
.http-var-modal-body {{ padding: 20px; }}
.http-var-list {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; }}
.http-var-choice {{ width: 100%; border: 1px solid #DDE6F1; border-radius: 12px; background: #F8FBFF; color: #0F3F77; padding: 18px 16px; text-align: left; font-size: 1em; font-weight: 600; cursor: pointer; font-family: var(--ops-ui-font, "Tahoma", sans-serif); }}
.http-var-choice:hover {{ background: #EDF5FF; border-color: #BCD2EC; }}
.http-var-wizard {{ display: none; }}
.http-var-wizard.open {{ display: block; }}
.http-var-row {{ margin-bottom: 16px; }}
.http-var-row:last-child {{ margin-bottom: 0; }}
.http-var-row label {{ display: block; margin-bottom: 6px; font-weight: 500; }}
.http-var-option-list {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; }}
.http-var-option {{ width: 100%; border: 1px solid #DDE6F1; border-radius: 12px; background: #FAFCFF; color: #1F2937; padding: 14px; text-align: left; cursor: pointer; font-family: var(--ops-ui-font, "Tahoma", sans-serif); }}
.http-var-option:hover {{ background: #F0F7FF; border-color: #BCD2EC; }}
.http-var-option strong {{ display: block; font-size: 1em; font-weight: 600; margin-bottom: 4px; color: #0F3F77; font-family: var(--ops-ui-font, "Tahoma", sans-serif); }}
.http-var-option span {{ display: block; font-size: 0.92em; color: #5B6470; font-family: var(--ops-ui-font, "Tahoma", sans-serif); }}
.http-var-modal button, .http-var-modal input, .http-var-modal textarea, .http-var-modal select {{ font-family: var(--ops-ui-font, "Tahoma", sans-serif); }}
@media(prefers-color-scheme:dark){{
.http-var-badge {{ background: transparent; color: rgba(187, 134, 252, 0.82); }}
.http-var-badge:hover {{ background: transparent; color: rgba(187, 134, 252, 1); }}
.http-var-modal {{ background: #1E1E1E; }}
.http-var-modal-header {{ border-bottom-color: #333; }}
.http-var-modal-close, .http-var-modal-back {{ color: #AAA; }}
.http-var-modal-close:hover, .http-var-modal-back:hover {{ background: transparent; color: #FFF; }}
.http-var-choice {{ background: #252525; border-color: #3A3A3A; color: #E5E7EB; }}
.http-var-choice:hover {{ background: #2E2E2E; border-color: #4A4A4A; }}
.http-var-option {{ background: #252525; border-color: #3A3A3A; color: #E5E7EB; }}
.http-var-option:hover {{ background: #2E2E2E; border-color: #4A4A4A; }}
.http-var-option strong {{ color: #EAF2FF; }}
.http-var-option span {{ color: #BFC6CF; }}
.http-var-row label {{ color: #E0E0E0; }}
}}
</style>
<script>
var httpVarTargetField = null;
var httpAuthType = document.getElementById('httpAuthType');
var httpAuthUserFields = document.getElementById('httpAuthUserFields');
var httpAuthApiKeyFields = document.getElementById('httpAuthApiKeyFields');
var httpHeaderRows = document.getElementById('httpHeaderRows');
var httpUrl = document.getElementById('httpUrl');
function syncHttpMulticastFields() {{
  var usesMulticast = /\\$\\{{multicast(?:ip|address|port)\\}}/i.test(httpUrl.value);
  document.getElementById('httpMulticastFields').style.display = usesMulticast ? 'grid' : 'none';
}}
function syncHttpAuthFields() {{
  var authType = (httpAuthType.value || 'none').toLowerCase();
  httpAuthUserFields.style.display = authType === 'basic' || authType === 'digest' ? 'grid' : 'none';
  httpAuthApiKeyFields.style.display = authType === 'apikey' ? 'grid' : 'none';
}}
function openHttpVarPicker(fieldId) {{
  httpVarTargetField = document.getElementById(fieldId);
  document.getElementById('httpVarBackdrop').classList.add('open');
  document.getElementById('httpVarModal').classList.add('open');
  document.documentElement.style.overflow = 'hidden';
  if (window.parent && window.parent !== window) {{
    window.parent.postMessage({{ type: 'ops-frame-height-lock' }}, window.location.origin);
  }}
  httpVarShowList();
}}
function closeHttpVarPicker() {{
  document.getElementById('httpVarBackdrop').classList.remove('open');
  document.getElementById('httpVarModal').classList.remove('open');
  document.documentElement.style.overflow = '';
  if (window.parent && window.parent !== window) {{
    window.parent.postMessage({{ type: 'ops-frame-height-unlock' }}, window.location.origin);
  }}
  httpVarTargetField = null;
}}
function httpVarShowList() {{
  document.getElementById('httpVarList').style.display = 'grid';
  var wizards = document.querySelectorAll('.http-var-wizard');
  for (var i = 0; i < wizards.length; i++) wizards[i].classList.remove('open');
  document.getElementById('httpVarBack').classList.remove('visible');
  document.getElementById('httpVarTitle').textContent = 'Insert Variable';
}}
function httpVarWizard(key) {{
  document.getElementById('httpVarList').style.display = 'none';
  var wizards = document.querySelectorAll('.http-var-wizard');
  for (var i = 0; i < wizards.length; i++) wizards[i].classList.remove('open');
  var titles = {{'shortmessage':'Short Message','longmessage':'Long Message','date':'Date','datetime':'Date + Time','time':'Time','sender':'Sender','messagespecific':'Message Specific'}};
  document.getElementById('httpVarTitle').textContent = titles[key] || 'Insert Variable';
  var id = 'httpVarWizard' + key.charAt(0).toUpperCase() + key.slice(1);
  var wizard = document.getElementById(id);
  if (wizard) wizard.classList.add('open');
  if (key === 'longmessage') document.getElementById('httpVarFilterMarkdown').checked = false;
  document.getElementById('httpVarBack').classList.add('visible');
}}
function httpVarInsertLongMessage(spaceFormat) {{
  var filter = document.getElementById('httpVarFilterMarkdown').checked ? ':filtermd' : '';
  httpVarInsert('${{longmessage:' + spaceFormat + filter + '}}');
}}
function httpVarInsert(snippet, trailingChars = 0) {{
  if (!httpVarTargetField) {{ closeHttpVarPicker(); return; }}
  var field = httpVarTargetField;
  var val = field.value || '';
  var start = typeof field.selectionStart === 'number' ? field.selectionStart : val.length;
  var end = typeof field.selectionEnd === 'number' ? field.selectionEnd : val.length;
  field.value = val.slice(0, start) + snippet + val.slice(end);
  var caret = start + snippet.length - trailingChars;
  if (typeof field.setSelectionRange === 'function') field.setSelectionRange(caret, caret);
  field.dispatchEvent(new Event('input', {{bubbles: true}}));
  field.focus();
  closeHttpVarPicker();
}}
function syncHttpVsOptions() {{
  var type = document.getElementById('httpVsType').value;
  document.getElementById('httpVsRange').style.display = type === 'range' ? 'grid' : 'none';
  document.getElementById('httpVsDropdown').style.display = type === 'dropdown' ? 'block' : 'none';
  if (type === 'dropdown' && !document.getElementById('httpVsChoiceRows').children.length) addHttpVsChoiceRow();
}}
function addHttpVsChoiceRow(value, label) {{
  var row = document.createElement('div');
  row.className = 'http-vs-choice-row';
  row.style.cssText = 'display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr) auto;gap:8px;align-items:center';
  row.innerHTML = '<input class="control http-vs-choice-value" placeholder="Value"><input class="control http-vs-choice-label" placeholder="Friendly name"><button type="button" class="danger" title="Remove selection">&minus;</button>';
  row.querySelector('.http-vs-choice-value').value = value || '';
  row.querySelector('.http-vs-choice-label').value = label || '';
  row.querySelector('button').addEventListener('click', function() {{ row.remove(); }});
  document.getElementById('httpVsChoiceRows').appendChild(row);
}}
function httpVarInsertMessageSpecific() {{
  var brand = document.getElementById('httpVsBrand').value.trim();
  var name = document.getElementById('httpVsName').value.trim();
  var type = document.getElementById('httpVsType').value;
  var defaultValue = document.getElementById('httpVsDefault').value.trim();
  if (!name) {{ document.getElementById('httpVsName').focus(); return; }}
  var token = type;
  if (type === 'range') {{
    token = 'r_' + (document.getElementById('httpVsMin').value || '1') + '_' + (document.getElementById('httpVsMax').value || '100');
  }} else if (type === 'dropdown') {{
    var rows = Array.prototype.slice.call(document.querySelectorAll('#httpVsChoiceRows .http-vs-choice-row'));
    var choices = [], labels = [];
    rows.forEach(function(row) {{
      var value = row.querySelector('.http-vs-choice-value').value.trim();
      if (!value) return;
      choices.push(value);
      labels.push(row.querySelector('.http-vs-choice-label').value.trim() || value);
    }});
    if (!choices.length) {{
      if (!rows.length) addHttpVsChoiceRow();
      document.querySelector('#httpVsChoiceRows .http-vs-choice-value').focus();
      return;
    }}
    token = 'dd[' + choices.join(',') + '](' + labels.join(',') + ')';
  }}
  httpVarInsert('${{vs:' + [brand, name, token, defaultValue].join(',') + '}}');
}}
function removeHttpHeaderRow(button) {{
  var row = button.closest('.http-header-row');
  if (row) row.remove();
  if (!httpHeaderRows.children.length) addHttpHeaderRow();
}}
function addHttpHeaderRow(name, value) {{
  name = name || ''; value = value || '';
  var wrapper = document.createElement('div');
  wrapper.className = 'http-header-row';
  wrapper.style.display = 'grid';
  wrapper.style.gridTemplateColumns = 'minmax(0,1fr) minmax(0,2fr) auto';
  wrapper.style.gap = '10px';
  wrapper.style.alignItems = 'end';
  var uid = 'hdrval_' + Date.now() + '_' + Math.random().toString(36).slice(2,8);
  wrapper.innerHTML = '<div class="row"><label>Header Name</label><input class="control" name="header_name" placeholder="ex: Content-Type"></div><div class="row"><label>Header Value</label><div class="http-var-wrap"><input class="control" id="' + uid + '" name="header_value" placeholder="ex: application/json"><button type="button" class="http-var-badge" onclick="openHttpVarPicker(\\\'' + uid + '\\\')" title="Insert Variable">&#36;&#123;x&#125;</button></div></div><button class="danger" type="button">Remove</button>';
  wrapper.querySelector('input[name="header_name"]').value = name;
  wrapper.querySelector('#' + uid).value = value;
  wrapper.querySelector('button.danger').addEventListener('click', function() {{ removeHttpHeaderRow(this); }});
  httpHeaderRows.appendChild(wrapper);
}}
document.getElementById('addHttpHeaderRow').addEventListener('click', function() {{ addHttpHeaderRow(); }});
httpAuthType.addEventListener('change', syncHttpAuthFields);
syncHttpAuthFields();
httpUrl.addEventListener('input', syncHttpMulticastFields);
syncHttpMulticastFields();
document.addEventListener('keydown', function(e) {{ if (e.key === 'Escape') closeHttpVarPicker(); }});
</script>"""


def http_request_space_value(text, space_format="%20", *, location="body"):
    raw_text = str(text or "")
    if location == "url":
        raw_text = urllib.parse.quote(raw_text, safe=" ")
    token = str(space_format or "%20").strip().lower() or "%20"
    if token == "_":
        return raw_text.replace(" ", "_")
    if token == "+":
        return raw_text.replace(" ", "+")
    if token == "nospace":
        return raw_text.replace(" ", "")
    return raw_text.replace(" ", "%20")


def http_request_color_value(value):
    raw = re.sub(r"[^0-9a-fA-F]", "", str(value or "").strip().lstrip("#"))
    if len(raw) == 3:
        raw = "".join(ch * 2 for ch in raw)
    if len(raw) >= 6:
        raw = raw[:6]
    return raw.upper() if len(raw) == 6 else ""


def http_request_media_sections(text, media):
    parts = []
    visible = [True]
    start = 0
    for match in HTTP_REQUEST_MEDIA_SECTION_RE.finditer(text):
        if visible[-1]:
            parts.append(text[start:match.start()])
        condition, end = match.groups()
        if end:
            if len(visible) == 1:
                raise ValueError("HTTP request template has an unmatched ${endif}.")
            visible.pop()
        else:
            negated = condition.startswith("!")
            flag = media.get(condition.lstrip("!").lower(), False)
            visible.append(visible[-1] and (flag != negated))
        start = match.end()
    if len(visible) != 1:
        raise ValueError("HTTP request template is missing ${endif}.")
    parts.append(text[start:])
    return "".join(parts)


def http_request_expand_variables_with_cursor(text, metadata, cursor, space_format="%20", *, location="body"):
    raw_text = str(text or "")
    if not raw_text:
        return raw_text
    payload = metadata if isinstance(metadata, dict) else {}
    has_audio = bool(payload.get("hasaudio"))
    has_visual = bool(payload.get("hasvisual"))
    media = {"hasaudio": has_audio, "isaudible": has_audio,
             "hasvisual": has_visual, "isvisual": has_visual}
    raw_text = http_request_media_sections(raw_text, media)
    raw_text = HTTP_REQUEST_MEDIA_RE.sub(
        lambda match: "true" if media[match.group(1).lower()] else "false", raw_text
    )
    raw_text = HTTP_REQUEST_MULTICAST_RE.sub(
        lambda match: str(payload.get("multicastport" if match.group(1).lower() == "port" else "multicastip") or ""),
        raw_text,
    )
    issued = payload.get("issued")
    if not isinstance(issued, datetime):
        issued = datetime.now()

    try:
        from broadcasts import parse_vendor_specific
        message_values = parse_vendor_specific(payload.get("vendor_specific") or "").get(HTTP_REQUEST_MODULE, {})
    except Exception:
        message_values = {}
    if not isinstance(message_values, dict):
        message_values = {}

    def replace_message_variable(match):
        definition = http_request_message_variable_definition(match.group(1))
        if not definition:
            return match.group(0)
        value = message_values.get(definition["key"], definition["default"])
        value = definition["default"] if value in (None, "") else value
        return http_request_space_value(value, space_format, location=location)

    def replace(match):
        key = str(match.group(1) or "").strip().lower()
        option = str(match.group(2) or "").strip()
        if key == "longmessage":
            options = [part.strip() for part in option.lower().split(":")]
            if "filtermd" in options:
                value = filter_message_markdown(payload.get(key))
                if location == "header":
                    value = value.replace("\n", "%0A")
                selected_space_format = next(
                    (part for part in options if part in {"%20", "_", "+", "nospace"}),
                    space_format,
                )
                return http_request_space_value(value, selected_space_format, location=location)
        if key in {"shortmessage", "longmessage"}:
            return http_request_space_value(payload.get(key) or "", option or space_format, location=location)
        if key == "color":
            return http_request_color_value(payload.get("color"))
        if key == "fontname":
            value = str(payload.get("font") or "")
            return urllib.parse.quote(value, safe="") if location == "url" else value
        return match.group(0)

    replaced = HTTP_REQUEST_MESSAGE_VARIABLE_RE.sub(replace_message_variable, raw_text)
    replaced = HTTP_REQUEST_VARIABLE_RE.sub(replace, replaced)
    return expand_message_variables(
        replaced,
        cursor,
        sender=str(payload.get("sender") or "").strip(),
        sender_context=payload,
        now=issued,
    )


def http_request_expand_variables(text, metadata, space_format="%20"):
    raw_text = str(text or "")
    if not raw_text:
        return raw_text
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            return http_request_expand_variables_with_cursor(raw_text, metadata or {}, cur, space_format=space_format)
    finally:
        conn.close()


class BuiltinHttpRequestWeb:
    def templates(self):
        ensure_httprequest_schema()
        return sip_query_all(
            f"SELECT id, title, description FROM `{HTTP_REQUEST_TEMPLATE_TABLE}` ORDER BY title, id"
        )

    def forms(self):
        forms = {
            "request": {"label": HTTP_REQUEST_NAME, "description": HTTP_REQUEST_DESCRIPTION},
        }
        for row in self.templates():
            forms[f"template-{row['id']}"] = {"label": row["title"], "description": row["description"]}
        return forms

    def upload_template(self, upload):
        if not upload or not upload.filename.lower().endswith(".xml"):
            raise ValueError("Choose an XML template with the .xml extension.")
        raw = upload.stream.read(HTTP_REQUEST_TEMPLATE_MAX_XML_BYTES + 1)
        return self.save_template(raw)

    def save_template(self, raw):
        template = http_request_parse_template(raw)
        if template["request"].get("status_check", "disabled") not in HTTP_REQUEST_STATUS_MODES:
            raise ValueError("The template status_check must be disabled, ping, or options.")
        template_id = hashlib.sha256(raw).hexdigest()
        ensure_httprequest_schema()
        sip_execute(
            f"INSERT INTO `{HTTP_REQUEST_TEMPLATE_TABLE}` (id, title, description, definition) VALUES (%s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE id=id",
            (template_id, template["title"], template["description"], json.dumps(template, ensure_ascii=False)),
        )
        return template["title"]

    def delete_template(self, template_id):
        if not re.fullmatch(r"[a-f0-9]{64}", template_id):
            raise ValueError("Invalid HTTP template.")
        ensure_httprequest_schema()
        http_request_template_transaction(template_id, (
            (f"UPDATE `{HTTP_REQUEST_TABLE}` SET template_id=NULL, template_values=NULL WHERE template_id=%s", (template_id,)),
            (f"DELETE FROM `{HTTP_REQUEST_TEMPLATE_TABLE}` WHERE id=%s", (template_id,)),
        ))

    def render_message_vendor_specific(self, value="", field_name="", context=None):
        try:
            from broadcasts import parse_vendor_specific
            current = parse_vendor_specific(json.dumps({HTTP_REQUEST_MODULE: value})).get(HTTP_REQUEST_MODULE, {}) if not isinstance(value, dict) else value
        except Exception:
            current = {}
        if not isinstance(current, dict):
            current = {}
        definitions = http_request_message_variable_definitions()
        if not definitions:
            return ""
        groups = {}
        for definition in definitions:
            group_key = definition["brand"].casefold()
            groups.setdefault(group_key, {"title": definition["brand"], "items": []})["items"].append(definition)
        sections = []
        for group in groups.values():
            brand, items = group["title"], group["items"]
            fields = []
            for item in items:
                key, label = item["key"], h(item["name"])
                saved = str(current.get(key) or "")
                placeholder = h(item["default"])
                name = h(f"{field_name}__{key}")
                if item["type"] == "dropdown":
                    if item["default"] in item["options"]:
                        placeholder = h(item["option_labels"][item["options"].index(item["default"])])
                    choices = [f'<option value="">{placeholder or "Select..."}</option>']
                    choices.extend(
                        f'<option value="{h(option)}"{" selected" if saved == option else ""}>{h(item["option_labels"][index])}</option>'
                        for index, option in enumerate(item["options"])
                    )
                    control = f'<select class="control" name="{name}">{"".join(choices)}</select>'
                else:
                    attrs = ' type="text"'
                    if item["type"] == "num":
                        attrs = ' type="number"'
                    elif item["type"] == "abc":
                        attrs = ' type="text" pattern="[A-Za-z ]*" title="Letters only"'
                    elif item["type"] == "range":
                        attrs = f' type="number" min="{item["min"]:g}" max="{item["max"]:g}"'
                    control = f'<input class="control" name="{name}" value="{h(saved)}" placeholder="{placeholder}"{attrs}>'
                fields.append(f'<div class="row"><label>{label}</label>{control}</div>')
            sections.append({"title": brand or HTTP_REQUEST_NAME,
                             "html": '<div class="grid">' + "".join(fields) + '</div>'})
        return {"sections": sections}

    def render_form(self, form_type, request, conn_factory, page, user):
        ensure_httprequest_schema()
        template_id = form_type.removeprefix("template-") if form_type.startswith("template-") else None
        if form_type != "request" and template_id is None:
            return page("Endpoint Form", "<h1>Endpoint form not found</h1>", "endpoints", user, status=404)
        return self.render_editor(request, page, user, template_id=template_id)

    def render_action(self, action, endpoint_id, request, conn_factory, page, user):
        kind, _, row_id = str(endpoint_id or "").partition("-")
        if action not in {"edit", "delete"} or kind != "request" or not row_id.isdigit():
            return page("Endpoint Action", "<h1>Invalid endpoint action</h1>", "endpoints", user, status=400)
        row = http_request_row(row_id)
        if not row:
            return page("Endpoint Action", "<h1>Endpoint not found</h1>", "endpoints", user, status=404)
        if action == "edit":
            return self.render_editor(request, page, user, row=row, template_id=row.get("template_id"))
        if request.method == "POST":
            sip_execute(f"DELETE FROM `{HTTP_REQUEST_TABLE}` WHERE id=%s", (row_id,))
            return self.saved_page(page, user)
        body = f"""<form method="post" class="grid surface">
<p class="meta">Delete {h(row.get("name") or endpoint_id)}?</p>
<button class="danger" type="submit">Delete Endpoint</button></form>"""
        return page("Endpoint Action", sip_form_frame(body), "endpoints", user)

    def render_editor(self, request, page, user, *, row=None, template_id=None):
        row = row or {}
        form = request.form if request.method == "POST" else None
        error = ""
        if row and not template_id and form is not None and form.get("template_id"):
            form = None
            error = "The HTTP template was deleted. Review the request before saving."
        values = http_request_form_values(form, row)
        template = None
        field_values = {}
        if template_id:
            templates = sip_query_all(
                f"SELECT definition FROM `{HTTP_REQUEST_TEMPLATE_TABLE}` WHERE id=%s", (template_id,)
            )
            if not templates:
                return page("Endpoint Form", "<h1>HTTP template not found</h1>", "endpoints", user, status=404)
            template = json.loads(templates[0]["definition"])
            saved = json.loads(row.get("template_values") or "{}")
            if form is None:
                values["name"] = row.get("name") or template["title"]
            if "status_check" in template["request"]:
                values["status_check"] = template["request"]["status_check"]
            field_values = {
                key: form.get(f"template_{key}", "") if form is not None else saved.get(key, field["default"])
                for key, field in template["fields"].items()
            }

        if form is not None:
            try:
                request_values = values
                if template:
                    request_values = {
                        **http_request_form_values(None),
                        **http_request_expand_template(template, field_values),
                        "name": values["name"],
                        "status_check": values["status_check"],
                    }
                clean = http_request_clean_values(request_values)
                clean.update(
                    headers_json=json.dumps(clean["headers"]),
                    template_id=template_id,
                    template_values=json.dumps(field_values) if template else None,
                )
                params = tuple(clean[key] for key in HTTP_REQUEST_COLUMNS)
                if row:
                    assignments = ", ".join(f"`{key}`=%s" for key in HTTP_REQUEST_COLUMNS)
                    sql = f"UPDATE `{HTTP_REQUEST_TABLE}` SET {assignments} WHERE id=%s"
                    params = (*params, row["id"])
                else:
                    placeholders = ", ".join(["%s"] * len(params))
                    sql = f"INSERT INTO `{HTTP_REQUEST_TABLE}` ({HTTP_REQUEST_COLUMN_LIST}) VALUES ({placeholders})"
                if template_id:
                    http_request_template_transaction(template_id, ((sql, params),))
                else:
                    sip_execute(sql, params)
                return self.saved_page(page, user)
            except ValueError as exc:
                error = str(exc)

        submit_label = "Save HTTP Request" if row else "Add HTTP Request"
        if template:
            body = http_request_template_form_html(
                template, template_id, values["name"], values["status_check"], field_values, error, submit_label,
            )
        else:
            body = http_request_form_html(values, error, submit_label)
        return page(template["title"] if template else HTTP_REQUEST_NAME, sip_form_frame(body), "endpoints", user)

    @staticmethod
    def saved_page(page, user):
        return page("Endpoint Saved", "<script>window.top.location.href='/admin/manage-endpoints'</script><p>Endpoint saved.</p>", "endpoints", user)

    def render_settings(self, request, conn_factory, page, user):
        return page(HTTP_REQUEST_NAME, "<p>No additional settings are required for HTTP Request.</p>", "endpoints", user)


@dataclass(frozen=True)
class HttpRequestMulticastRange:
    first_address: ipaddress.IPv4Address
    last_address: ipaddress.IPv4Address
    first_port: int
    last_port: int

    def contains(self, address, port):
        return self.first_address <= address <= self.last_address and self.first_port <= port <= self.last_port

    def intersection(self, other):
        return HttpRequestMulticastRange(
            max(self.first_address, other.first_address), min(self.last_address, other.last_address),
            max(self.first_port, other.first_port), min(self.last_port, other.last_port),
        )

    @staticmethod
    def random_free_index(size, occupied):
        if len(occupied) >= size:
            return None
        index = random.randrange(size - len(occupied))
        for reserved in sorted(occupied):
            if reserved > index:
                break
            index += 1
        return index

    def available_destination(self, used, previous=None):
        first_even_port = self.first_port + self.first_port % 2
        if self.first_address > self.last_address or first_even_port > self.last_port:
            return None
        first = int(self.first_address)
        address_count = int(self.last_address) - first + 1
        port_count = (self.last_port - first_even_port) // 2 + 1
        occupied_addresses = {
            int(address) - first for address in used if self.first_address <= address <= self.last_address
        }
        previous_index = None
        if previous and self.contains(*previous):
            address_index = int(previous[0]) - first
            previous_index = address_index * port_count + (previous[1] - first_even_port) // 2
            if len(occupied_addresses) + 1 < address_count:
                occupied_addresses.add(address_index)
        address_index = self.random_free_index(address_count, occupied_addresses)
        if address_index is not None:
            skipped = {previous_index % port_count} if (
                previous_index is not None
                and (port_count > 1 or previous_index // port_count == address_index)
            ) else set()
            port_index = self.random_free_index(port_count, skipped)
            if port_index is not None:
                return ipaddress.IPv4Address(first + address_index), first_even_port + 2 * port_index

        occupied_pairs = {
            (int(address) - first) * port_count + (port - first_even_port) // 2
            for address, ports in used.items()
            for port in ports
            if self.contains(address, port) and port % 2 == 0
        }
        total = address_count * port_count
        if previous_index is not None and len(occupied_pairs | {previous_index}) < total:
            occupied_pairs.add(previous_index)
        index = self.random_free_index(total, occupied_pairs)
        if index is None:
            return None
        address_index, port_index = divmod(index, port_count)
        return ipaddress.IPv4Address(first + address_index), first_even_port + 2 * port_index


class HttpRequestMulticast:
    def __init__(self, address, port, codec, on_event):
        self.address = address
        self.port = port
        self.codec = codec
        self.audiences = set()
        self.requests = {}
        self.stream_ids = set()
        self.closing = False
        self.send_enabled = threading.Event()
        self.channel = MulticastRTPEndpointChannel(
            {"id": f"{address}:{port}", "address": str(address), "port": port, "codec": codec},
            on_event,
            send_enabled=self.send_enabled,
        )


class BuiltinHttpRequestModule:
    def __init__(self):
        self.lock = threading.Lock()
        self.streams = {}
        self.channels = {}
        self.last_multicast_destination = None
        self.requests = ThreadPoolExecutor(max_workers=16, thread_name_prefix="http-endpoint")

    def get_endpoint_status(self):
        return get_http_request_endpoint_status()

    def handle_dispatch(self, action, stream_id, msg_id, sub_targets, metadata=None):
        if action not in {"prepare_audio", "prepare_livepage", "sendmsg"}:
            return
        has_audio = action != "sendmsg"
        payload = dict(metadata or {})
        if msg_id and "type" not in payload:
            payload = {**(fetch_broadcast(msg_id) or {}), **payload}
        has_visual = any(str(payload.get(key) or "").strip() for key in ("shortmessage", "longmessage", "image"))
        payload.update(hasaudio=has_audio, hasvisual=has_visual)
        audio_only = (has_audio or is_audio_type(payload.get("type"))) and not has_visual
        rows = [
            row for row in http_request_rows_for_targets(sub_targets)
            if not (audio_only and row.get("include_audio_only") in (0, "0"))
        ]
        managed = {
            row["id"]: row for row in rows if has_audio and HTTP_REQUEST_MULTICAST_RE.search(row.get("url") or "")
        }
        for row in rows:
            if row["id"] not in managed:
                self.requests.submit(self.dispatch_request, row, payload, stream_id)
        if not has_audio:
            return
        if not managed:
            mark_ready(HTTP_REQUEST_MODULE, stream_id)
            return
        reserved = multicast_rtp_rows()
        with self.lock:
            with stream_states_lock:
                dispatch_state = stream_states.get(stream_id)
                if dispatch_state is None or dispatch_state.ending:
                    return
            starts = self.prepare_multicast(stream_id, managed.values(), payload, reserved)
        done, pending = wait(starts, timeout=8.0)
        for future in pending:
            future.add_done_callback(lambda _, sid=stream_id: self.enable_ready_multicast(sid))
        audio_ready = self.enable_ready_multicast(stream_id)
        if len(managed) < len(rows) or has_visual or audio_ready or any(future.result() is False for future in done):
            mark_ready(HTTP_REQUEST_MODULE, stream_id)
        else:
            mark_failed(HTTP_REQUEST_MODULE, stream_id)

    def enable_ready_multicast(self, stream_id):
        ready = False
        with self.lock:
            if stream_id not in self.streams:
                return False
            for stream in self.channels.values():
                if stream.closing or stream_id not in stream.stream_ids:
                    continue
                futures = [future for _, _, future in stream.requests.values()]
                if all(future.done() for future in futures) and any(future.result() is True for future in futures):
                    stream.send_enabled.set()
                ready |= stream.send_enabled.is_set()
        return ready

    def prepare_multicast(self, stream_id, rows, metadata, reserved):
        """Reserve destinations and schedule subscriptions with the runtime lock held."""
        audience = frozenset(row["id"] for row in rows)
        pending = {}
        starts = []
        state = MulticastRTPStreamState(stream_id)
        self.streams[stream_id] = state
        for row in rows:
            endpoint_id = row["id"]
            mode = row["simultaneous_mode"]
            limits = HttpRequestMulticastRange(
                *http_request_multicast_range(row["multicast_range_start"], row["multicast_range_end"]),
                *http_request_multicast_port_range(
                    row.get("multicast_port_start", HTTP_REQUEST_MULTICAST_PORT_RANGE[0]),
                    row.get("multicast_port_end", HTTP_REQUEST_MULTICAST_PORT_RANGE[1]),
                ),
            )
            blocked = any(
                endpoint_id in stream.requests
                and (mode == "deny" or stream.requests[endpoint_id][0]["simultaneous_mode"] == "deny")
                and (stream.closing or stream.audiences != {audience}
                     or stream.codec != row["multicast_codec"] or not limits.contains(stream.address, stream.port))
                for stream in self.channels.values()
            )
            if blocked:
                log(f"http multicast busy endpoint={endpoint_id} stream={stream_id}")
                self.dispatch_visual(row, metadata, stream_id)
                continue
            pending[endpoint_id] = (row, limits)

        for stream in sorted(self.channels.values(), key=lambda stream: stream.audiences != {audience}):
            if stream.closing:
                continue
            matching_audience = stream.audiences == {audience}
            can_mix = all(
                row["simultaneous_mode"] == "mix" for row, _, _ in stream.requests.values()
            )
            compatible = [
                endpoint_id for endpoint_id, (row, limits) in pending.items()
                if row["multicast_codec"] == stream.codec and limits.contains(stream.address, stream.port)
                and (matching_audience or (can_mix and row["simultaneous_mode"] == "mix"))
            ]
            if compatible:
                subscribers = [pending.pop(endpoint_id)[0] for endpoint_id in compatible]
                starts.extend(self.attach_multicast(stream, state, audience, subscribers, metadata))

        used = {}
        for row in reserved:
            if row.get("address") and row.get("port"):
                address = ipaddress.ip_address(row["address"])
                if address.version == 4:
                    used.setdefault(address, set()).add(int(row["port"]))
        for stream in self.channels.values():
            used.setdefault(stream.address, set()).add(stream.port)
        while pending:
            endpoint_id = min(pending, key=lambda key: (pending[key][1].last_address, pending[key][1].last_port))
            row, limits = pending.pop(endpoint_id)
            destination = limits.available_destination(used, self.last_multicast_destination)
            if destination is None:
                log(f"http multicast address or port range exhausted endpoint={endpoint_id} stream={stream_id}")
                self.dispatch_visual(row, metadata, stream_id)
                continue
            codec = row["multicast_codec"]
            subscribers = [row]
            for key, (candidate, candidate_limits) in list(pending.items()):
                if candidate["multicast_codec"] != codec:
                    continue
                shared_limits = limits.intersection(candidate_limits)
                shared_destination = shared_limits.available_destination(used, self.last_multicast_destination)
                if shared_destination is not None:
                    limits, destination = shared_limits, shared_destination
                    subscribers.append(pending.pop(key)[0])
            address, port = destination
            try:
                stream = HttpRequestMulticast(address, port, codec, self.handle_multicast_event)
            except (ValueError, OSError) as exc:
                log(f"http multicast start failed stream={stream_id}: {exc}")
                for candidate in subscribers:
                    self.dispatch_visual(candidate, metadata, stream_id)
                continue
            self.channels[stream.channel.key] = stream
            self.last_multicast_destination = destination
            used.setdefault(address, set()).add(port)
            starts.extend(self.attach_multicast(stream, state, audience, subscribers, metadata))
        return starts

    def attach_multicast(self, stream, state, audience, rows, metadata):
        source = stream.channel.attach_source(state.stream_id)
        if source is None:
            for row in rows:
                self.dispatch_visual(row, metadata, state.stream_id)
            return []
        stream.audiences.add(audience)
        stream.stream_ids.add(state.stream_id)
        state.add_source(stream.channel.key, source)
        payload = {**metadata, "multicastip": str(stream.address), "multicastport": stream.port}
        starts = []
        for row in rows:
            previous = stream.requests.get(row["id"])
            if previous and not (previous[2].done() and previous[2].result() is not True):
                starts.append(previous[2])
                self.dispatch_visual(row, metadata, state.stream_id)
                continue
            future = self.requests.submit(self.start_multicast, stream, row, payload, state.stream_id, time.monotonic() + 7)
            stream.requests[row["id"]] = (row, payload, future)
            starts.append(future)
        return starts

    def start_multicast(self, stream, row, payload, stream_id, deadline):
        if stream.closing or time.monotonic() >= deadline:
            return None
        delay_ms = http_request_multicast_delay_ms(
            row.get("multicast_start_delay_ms", HTTP_REQUEST_MULTICAST_DELAY_MS)
        )
        sent = self.dispatch_request(row, payload, stream_id, start=True)
        if sent:
            stream.channel.stop_event.wait(delay_ms / 1000)
        elif sent is None and not stream.closing:
            self.dispatch_visual(row, payload, stream_id)
        return sent

    def dispatch_visual(self, row, metadata, stream_id):
        if metadata["hasvisual"]:
            payload = {**metadata, "hasaudio": False, "multicastip": "", "multicastport": ""}
            self.requests.submit(self.dispatch_request, row, payload, stream_id)

    def dispatch_request(self, row, metadata, stream_id, *, start=False, stop=False):
        try:
            conn = get_db_connection()
            try:
                with conn.cursor() as cur:
                    sent = self.send_request(row, metadata, cur, start=start, stop=stop)
            finally:
                conn.close()
            if sent:
                action = "stop" if stop else "start" if start else "send"
                log(f"http request {action} sent endpoint={row['id']} stream={stream_id}")
            return sent
        except Exception as exc:
            log(f"http request failed endpoint={row['id']} stream={stream_id}: {exc}")
            return None

    def handle_multicast_event(self, action, channel_key, stream_id, channel):
        if action not in {"finished", "close"}:
            return
        with self.lock:
            stream = self.channels.get(channel_key)
            if stream is None or stream.channel is not channel or stream.closing:
                return
            stream.stream_ids.discard(stream_id)
            if action == "close" or not stream.stream_ids:
                self.retire_multicast(stream)

    def retire_multicast(self, stream):
        stream.closing = True
        stream.channel.stop()
        threading.Thread(target=self.stop_multicast, args=(stream,), daemon=True).start()

    def stop_multicast(self, stream):
        stream.channel.thread.join()
        wait([future for _, _, future in stream.requests.values()])
        stops = [
            self.requests.submit(self.dispatch_request, row, {**payload, "hasvisual": False}, stream.channel.key, stop=True)
            for row, payload, future in stream.requests.values()
            if row.get("audio_stop_url") and future.result() is not False
        ]
        wait(stops)
        with self.lock:
            self.channels.pop(stream.channel.key, None)

    def send_request(self, row, metadata, cursor, *, start=False, stop=False):
        method = http_request_clean_method(row.get("method") or "POST")
        url = http_request_expand_variables_with_cursor(
            row.get("audio_stop_url" if stop else "url"), metadata or {}, cursor, location="url"
        )
        if not str(url or "").strip():
            return False
        headers = {"User-Agent": "OpenPagingServer"}
        for item in sip_clean_headers(row.get("headers_json")):
            name = http_request_expand_variables_with_cursor(item.get("name"), metadata or {}, cursor, space_format="_").strip()
            value = http_request_expand_variables_with_cursor(item.get("value"), metadata or {}, cursor, location="header")
            if not name or ":" in name or "\r" in name or "\n" in name:
                continue
            if "\r" in value or "\n" in value:
                continue
            headers[name] = value
        auth_type = http_request_clean_auth_type(row.get("auth_type") or "none")
        if auth_type == "apikey":
            api_header_name = http_request_expand_variables_with_cursor(row.get("auth_header_name"), metadata or {}, cursor, space_format="_").strip()
            api_header_value = http_request_expand_variables_with_cursor(row.get("auth_header_value"), metadata or {}, cursor, location="header")
            if api_header_name and ":" not in api_header_name and "\r" not in api_header_name and "\n" not in api_header_name and "\r" not in api_header_value and "\n" not in api_header_value:
                headers[api_header_name] = api_header_value
        body = "" if stop else http_request_expand_variables_with_cursor(row.get("body"), metadata or {}, cursor)
        body_bytes = body.encode("utf-8") if body != "" else None
        timeout = http_request_clean_timeout(row.get("timeout"))
        if start:
            delay_ms = row.get("multicast_start_delay_ms", HTTP_REQUEST_MULTICAST_DELAY_MS)
            timeout = min(timeout, 7 - http_request_multicast_delay_ms(delay_ms) / 1000)
        request_obj = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
        if auth_type == "basic":
            credentials = f"{str(row.get('auth_username') or '')}:{str(row.get('auth_password') or '')}"
            token = base64.b64encode(credentials.encode("utf-8")).decode("ascii")
            request_obj.add_header("Authorization", f"Basic {token}")
            opener = urllib.request.build_opener()
        elif auth_type == "digest":
            password_mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
            password_mgr.add_password(
                None,
                url,
                str(row.get("auth_username") or ""),
                str(row.get("auth_password") or ""),
            )
            opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(password_mgr))
        else:
            opener = urllib.request.build_opener()
        try:
            with opener.open(request_obj, timeout=timeout) as response:
                status_code = int(getattr(response, "status", 0) or response.getcode() or 0)
                if status_code >= 400:
                    raise RuntimeError(f"HTTP {status_code}")
                if urllib.parse.urlsplit(url).path in {"/broadcast", "/signmsg"}:
                    http_request_check_speaker_response(response)
                return True
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"HTTP {exc.code} {exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(str(getattr(exc, "reason", exc) or exc)) from exc
        except TimeoutError as exc:
            raise RuntimeError("request timed out") from exc
        except OSError as exc:
            raise RuntimeError(str(exc) or "request failed") from exc

    def receive_audio(self, chunk, stream_id):
        with self.lock:
            state = self.streams.get(stream_id)
        if state is not None:
            state.receive_audio(chunk)

    def end_stream(self, stream_id):
        with self.lock:
            state = self.streams.pop(stream_id, None)
        if state is not None:
            state.close()

    def shutdown(self):
        with self.lock:
            self.streams.clear()
            for stream in self.channels.values():
                if not stream.closing:
                    self.retire_multicast(stream)


def http_request_check_speaker_response(response):
    content_type = response.headers.get_content_type()
    if content_type not in {"text/xml", "application/xml"}:
        return
    try:
        root = ET.fromstring(response.read(16384))
    except ET.ParseError:
        return
    if root.tag.casefold() not in {"speakerresponse", "ipspeakerresponse"}:
        return
    for element in root:
        if element.tag.casefold() == "error":
            code = element.get("code", "").strip()
            description = " ".join(element.get("description", "").split())
            detail = " ".join(part for part in (code, description) if part)[:180]
            raise RuntimeError(f"Speaker rejected the request ({detail})" if detail else "Speaker rejected the request")


SERVICE_MONITOR_PRIORITIES = ("Low", "Normal", "High", "Emergency")
SERVICE_MONITOR_SUCCESS_REDIRECT = (
    "<script>window.top.location.href='/admin/manage-endpoints'</script><p>Endpoint saved.</p>"
)


def service_monitor_default_tts_token(text):
    """Encode a TTS token using the highest-priority local voice, else Google English."""
    try:
        from tts import available_tts_voices, encode_tts_token
    except Exception:
        return None
    try:
        voices = available_tts_voices()
    except Exception:
        voices = []
    chosen = None
    for voice in voices:
        if str(voice.get("engine") or "").strip().lower() in ("swift", "festival", "piper"):
            chosen = voice
            break
    if chosen is None:
        for preferred in ("en", "en-us", "en-gb"):
            for voice in voices:
                if str(voice.get("engine") or "").strip().lower() == "google" and str(voice.get("voice") or "").strip().lower() == preferred:
                    chosen = voice
                    break
            if chosen is not None:
                break
    if chosen is None:
        for voice in voices:
            if str(voice.get("engine") or "").strip().lower() == "google":
                chosen = voice
                break
    if chosen is None:
        return None
    try:
        return encode_tts_token({"engine": chosen.get("engine"), "voice": chosen.get("voice"), "text": text})
    except Exception:
        return None


def service_monitor_default_audio_entries(tts_text, candidates):
    entries = []
    try:
        from srv.web import app as webapp

        available = set(webapp.audio_files())
        for name in candidates:
            if name in available:
                entries.append(name)
                break
    except Exception:
        pass
    token = service_monitor_default_tts_token(tts_text)
    if token:
        entries.extend([token] * 5)
    return entries


def service_monitor_default_message(direction):
    ts = "${date+time:MM/DD/YYYY HH:mm:ss}"
    if direction == "down":
        short = "${monitorname} is down at " + ts
        longmsg = "${monitorname} went down at " + ts + ". Please investigate immediately.\n\n${status}"
        tts_text = "Attention! ${monitorname} went down at " + ts + ". Please investigate immediately."
        color = "D11010"
        priority = "High"
        audio = service_monitor_default_audio_entries(tts_text, SERVICE_MONITOR_DOWN_AUDIO_CANDIDATES)
        expires = "onup"
    else:
        short = "${monitorname} is up at " + ts
        longmsg = "${monitorname} is back up at " + ts + ".\n\n${status}"
        tts_text = "${monitorname} is back up at " + ts + "."
        color = "10D113"
        priority = "Normal"
        audio = service_monitor_default_audio_entries(tts_text, SERVICE_MONITOR_UP_AUDIO_CANDIDATES)
        expires = "0m"
    return {
        "shortmessage": short,
        "longmessage": longmsg,
        "icon": "",
        "color": color,
        "audio": audio,
        "priority": priority,
        "vendor_specific": "",
        "expires": expires,
        "send_all": "0",
        "groups": [],
    }


def service_monitor_draft_defaults():
    return {
        "name": "",
        "monitor_type": "ping",
        "check_interval": str(SERVICE_MONITOR_DEFAULT_INTERVAL),
        "retries": str(SERVICE_MONITOR_DEFAULT_RETRIES),
        "wait_for_up": str(SERVICE_MONITOR_DEFAULT_WAIT_FOR_UP),
        "disabled": "0",
        "host": "",
        "port": "",
        "http_url": "",
        "http_fail_codes": list(SERVICE_MONITOR_HTTP_DEFAULT_FAIL),
        "uk_base_url": "",
        "uk_api_key": "",
        "uk_monitor": "",
        "down_enabled": "0",
        "up_enabled": "0",
        "down": service_monitor_default_message("down"),
        "up": service_monitor_default_message("up"),
    }


def service_monitor_message_from_row(row, direction):
    return {
        "shortmessage": str(row.get(f"{direction}_shortmessage") or ""),
        "longmessage": str(row.get(f"{direction}_longmessage") or ""),
        "icon": str(row.get(f"{direction}_icon") or ""),
        "color": str(row.get(f"{direction}_color") or ""),
        "audio": [a for a in str(row.get(f"{direction}_audio") or "").split(":") if a],
        "priority": str(row.get(f"{direction}_priority") or "Normal"),
        "vendor_specific": str(row.get(f"{direction}_vendor_specific") or ""),
        "expires": str(row.get(f"{direction}_expires") or "manual"),
        "send_all": "1" if int(row.get(f"{direction}_send_all") or 0) else "0",
        "groups": [g for g in str(row.get(f"{direction}_groups") or "").split(".") if g],
    }


def service_monitor_draft_from_row(row):
    draft = service_monitor_draft_defaults()
    draft["name"] = str(row.get("name") or "")
    draft["monitor_type"] = str(row.get("monitor_type") or "ping")
    draft["check_interval"] = str(row.get("check_interval") or SERVICE_MONITOR_DEFAULT_INTERVAL)
    draft["retries"] = str(row.get("retries") if row.get("retries") is not None else SERVICE_MONITOR_DEFAULT_RETRIES)
    draft["wait_for_up"] = str(row.get("wait_for_up") if row.get("wait_for_up") is not None else SERVICE_MONITOR_DEFAULT_WAIT_FOR_UP)
    draft["disabled"] = "1" if int(row.get("disabled") or 0) else "0"
    draft["host"] = str(row.get("host") or "")
    draft["port"] = str(row.get("port")) if int(row.get("port") or 0) else ""
    draft["http_url"] = str(row.get("http_url") or "")
    draft["http_fail_codes"] = service_monitor_parse_fail_codes(row.get("http_fail_codes")) or list(
        SERVICE_MONITOR_HTTP_DEFAULT_FAIL
    )
    draft["uk_base_url"] = str(row.get("uk_base_url") or "")
    draft["uk_api_key"] = str(row.get("uk_api_key") or "")
    draft["uk_monitor"] = str(row.get("uk_monitor") or "")
    for direction in ("down", "up"):
        draft[f"{direction}_enabled"] = "1" if int(row.get(f"{direction}_enabled") or 0) else "0"
        draft[direction] = service_monitor_message_from_row(row, direction)
    return draft


def service_monitor_collect_config(draft, form):
    draft["name"] = str(form.get("name") or "").strip()
    draft["monitor_type"] = str(form.get("monitor_type") or "ping").strip().lower()
    draft["check_interval"] = str(form.get("check_interval") or "").strip()
    draft["retries"] = str(form.get("retries") or "").strip()
    draft["wait_for_up"] = str(form.get("wait_for_up") or "").strip()
    draft["disabled"] = "1" if form.get("disabled") else "0"
    draft["host"] = str(form.get("host") or "").strip()
    draft["port"] = str(form.get("port") or "").strip()
    draft["http_url"] = str(form.get("http_url") or "").strip()
    draft["http_fail_codes"] = service_monitor_parse_fail_codes(form.getlist("http_fail_codes"))
    draft["uk_base_url"] = str(form.get("uk_base_url") or "").strip()
    new_key = str(form.get("uk_api_key") or "").strip()
    if new_key:
        draft["uk_api_key"] = new_key
    draft["uk_monitor"] = str(form.get("uk_monitor") or "").strip()
    draft["down_enabled"] = "1" if form.get("down_enabled") else "0"
    draft["up_enabled"] = "1" if form.get("up_enabled") else "0"
    return draft


def service_monitor_collect_message(form):
    from srv.web.pages.messages.form_common import (
        message_expiration_from_form,
        message_multiline_text,
        resolve_message_icon_value,
        vendor_specific_from_form,
    )

    return {
        "shortmessage": str(form.get("shortmessage") or ""),
        "longmessage": message_multiline_text(form.get("longmessage") or ""),
        "icon": resolve_message_icon_value(form.get("icon") or ""),
        "color": str(form.get("color") or "").strip().lstrip("#").upper(),
        "audio": [v.strip() for v in form.getlist("audio_files[]") if v.strip()],
        "priority": str(form.get("priority") or "Normal"),
        "vendor_specific": vendor_specific_from_form(form),
        "expires": message_expiration_from_form(form),
        "send_all": "1" if form.get("send_all") and not all_recipients_disabled() else "0",
        "groups": [str(g).strip() for g in form.getlist("groups[]") if str(g).strip()],
    }


def service_monitor_row_values_from_draft(draft):
    name = str(draft.get("name") or "").strip()
    if not name:
        raise ValueError("Enter a name for this monitor.")
    monitor_type = service_monitor_clean_type(draft.get("monitor_type"))
    interval = service_monitor_clean_interval(draft.get("check_interval"))
    retries = service_monitor_clean_retries(draft.get("retries"))
    wait_for_up = service_monitor_clean_wait_for_up(draft.get("wait_for_up"))
    disabled = 1 if str(draft.get("disabled")) == "1" else 0
    host = str(draft.get("host") or "").strip()
    port = 0
    http_url = ""
    http_fail = []
    uk_base = ""
    uk_key = str(draft.get("uk_api_key") or "")
    uk_mon = ""
    if monitor_type == "ping":
        if not host:
            raise ValueError("Enter a host to ping.")
    elif monitor_type == "tcp":
        if not host:
            raise ValueError("Enter a host to probe.")
        port = service_monitor_clean_port(draft.get("port"))
    elif monitor_type == "sip":
        if not host:
            raise ValueError("Enter a SIP host.")
        port = service_monitor_clean_port(draft.get("port") or 5060)
    elif monitor_type == "http":
        http_url = str(draft.get("http_url") or "").strip()
        if not http_url:
            raise ValueError("Enter a URL to check.")
        http_fail = service_monitor_parse_fail_codes(draft.get("http_fail_codes")) or list(
            SERVICE_MONITOR_HTTP_DEFAULT_FAIL
        )
    elif monitor_type == "uptimekuma":
        uk_base = str(draft.get("uk_base_url") or "").strip()
        if not uk_base:
            raise ValueError("Enter the Uptime Kuma base URL.")
        if not uk_key:
            raise ValueError("Enter the Uptime Kuma API key.")
        uk_mon = str(draft.get("uk_monitor") or "").strip()
        if not uk_mon:
            raise ValueError("Select an Uptime Kuma monitor.")
    values = {
        "name": name,
        "monitor_type": monitor_type,
        "check_interval": interval,
        "retries": retries,
        "wait_for_up": wait_for_up,
        "disabled": disabled,
        "host": host,
        "port": port,
        "http_url": http_url,
        "http_fail_codes": json.dumps(http_fail),
        "uk_base_url": uk_base,
        "uk_api_key": uk_key,
        "uk_monitor": uk_mon,
    }
    disable_all_recipients = all_recipients_disabled()
    for direction in ("down", "up"):
        enabled = 1 if str(draft.get(f"{direction}_enabled")) == "1" else 0
        msg = draft.get(direction) or {}
        send_all = False
        groups = []
        if enabled:
            has_text = bool(
                str(msg.get("shortmessage") or "").strip() or str(msg.get("longmessage") or "").strip()
            )
            has_audio = bool(msg.get("audio"))
            if not has_text and not has_audio:
                raise ValueError(f"Add a message or audio for the monitor {direction} notification.")
            send_all = str(msg.get("send_all")) == "1" and not disable_all_recipients
            groups = list(msg.get("groups") or [])
            if not send_all and not groups:
                raise ValueError(f"Choose recipients for the monitor {direction} notification.")
        else:
            msg = {}
        values[f"{direction}_enabled"] = enabled
        values[f"{direction}_send_all"] = 1 if (enabled and send_all) else 0
        values[f"{direction}_groups"] = ".".join(groups)
        values[f"{direction}_shortmessage"] = str(msg.get("shortmessage") or "")
        values[f"{direction}_longmessage"] = str(msg.get("longmessage") or "")
        values[f"{direction}_icon"] = str(msg.get("icon") or "")
        values[f"{direction}_color"] = str(msg.get("color") or "")
        values[f"{direction}_audio"] = ":".join(msg.get("audio") or [])
        values[f"{direction}_priority"] = str(msg.get("priority") or "Normal")
        values[f"{direction}_vendor_specific"] = str(msg.get("vendor_specific") or "")
        values[f"{direction}_expires"] = str(msg.get("expires") or "manual")
    return values


def service_monitor_insert(values):
    ensure_servicemonitor_schema()
    cols = list(values.keys())
    sip_execute(
        f"INSERT INTO `{SERVICE_MONITOR_TABLE}` ({', '.join('`' + c + '`' for c in cols)}, `last_state`) "
        f"VALUES ({', '.join(['%s'] * len(cols))}, 'unchecked')",
        tuple(values[c] for c in cols),
    )


def service_monitor_update(row_id, values):
    ensure_servicemonitor_schema()
    cols = list(values.keys())
    sets = ", ".join(f"`{c}`=%s" for c in cols)
    sip_execute(
        f"UPDATE `{SERVICE_MONITOR_TABLE}` SET {sets}, `last_state`='unchecked', `last_checked`=NULL, `last_error`=NULL, `fail_count`=0 WHERE id=%s",
        tuple(values[c] for c in cols) + (row_id,),
    )


def service_monitor_message_summary(draft, direction):
    msg = draft.get(direction) or {}
    has_text = bool(str(msg.get("shortmessage") or "").strip() or str(msg.get("longmessage") or "").strip())
    has_audio = bool(msg.get("audio"))
    if not has_text and not has_audio:
        return "No message configured yet."
    if str(msg.get("send_all")) == "1" and not all_recipients_disabled():
        who = "All recipients"
    else:
        count = len(msg.get("groups") or [])
        who = f"{count} group(s)" if count else "No recipients selected"
    return f"Message ready \u2014 {who}."


SERVICE_MONITOR_CONFIG_SCRIPT = """
<style>
.sm-section{border:1px solid #e6e8eb;border-radius:6px;padding:12px;display:grid;gap:10px}
.sm-msg{display:block}
.sm-editor-frame{width:100%;border:1px solid #e6e8eb;border-radius:6px;background:#fff;display:block;min-height:220px}
@media(prefers-color-scheme:dark){.sm-section{border-color:#333}.sm-editor-frame{border-color:#333;background:#171717}}
html.sm-modal-active,html.sm-modal-active body{background:transparent !important;overflow:hidden !important;}
html.sm-modal-active body>*{visibility:hidden !important;}
html.sm-modal-active .sm-editor-frame.sm-active{visibility:visible !important;}
</style>
<script>
(function(){
  var typeSel = document.getElementById('smType');
  function show(sel, on){ document.querySelectorAll(sel).forEach(function(el){ el.style.display = on ? '' : 'none'; }); }
  function syncType(){
    var t = typeSel.value;
    show('.sm-host', t==='ping'||t==='tcp'||t==='sip');
    show('.sm-port', t==='tcp'||t==='sip');
    show('.sm-http', t==='http');
    show('.sm-uk', t==='uptimekuma');
  }
  typeSel.addEventListener('change', syncType);
  syncType();
  function syncMsg(cbId, blockId){
    var cb = document.getElementById(cbId), block = document.getElementById(blockId);
    if (cb && block) block.style.display = cb.checked ? '' : 'none';
  }
  var de = document.getElementById('smDownEnabled'), ue = document.getElementById('smUpEnabled');
  if (de) de.addEventListener('change', function(){ syncMsg('smDownEnabled','smDownBlock'); });
  if (ue) ue.addEventListener('change', function(){ syncMsg('smUpEnabled','smUpBlock'); });
  syncMsg('smDownEnabled','smDownBlock');
  syncMsg('smUpEnabled','smUpBlock');
  var loadBtn = document.getElementById('smUkLoad');
  if (loadBtn) loadBtn.addEventListener('click', function(){
    var status = document.getElementById('smUkStatus');
    var base = document.getElementById('smUkBase').value;
    var key = document.getElementById('smUkKey').value;
    var epEl = document.querySelector('input[name="endpoint_id"]');
    status.textContent = 'Loading...';
    var body = new URLSearchParams();
    body.append('base_url', base);
    body.append('api_key', key);
    if (epEl) body.append('endpoint_id', epEl.value);
    fetch('/admin/servicemonitor-kuma-monitors', {method:'POST', headers:{'Content-Type':'application/x-www-form-urlencoded'}, body: body.toString(), credentials:'same-origin'})
      .then(function(r){ return r.json(); })
      .then(function(data){
        if (!data.ok){ status.textContent = data.error || 'Failed to load monitors.'; return; }
        var sel = document.getElementById('smUkMonitor');
        var current = sel.value;
        sel.innerHTML = '';
        if (!data.monitors.length){ status.textContent = 'No monitors found.'; }
        else { status.textContent = data.monitors.length + ' monitor(s) loaded.'; }
        data.monitors.forEach(function(name){
          var opt = document.createElement('option');
          opt.value = name; opt.textContent = name;
          if (name === current) opt.selected = true;
          sel.appendChild(opt);
        });
      })
      .catch(function(){ status.textContent = 'Could not reach Uptime Kuma.'; });
  });
  window.addEventListener('message', function(ev){
    var d = ev.data;
    if (ev.origin !== window.location.origin || !d) return;
    if (d.type === 'sm-modal-overlay'){
      var frames2 = document.querySelectorAll('.sm-editor-frame');
      for (var j=0;j<frames2.length;j++){
        if (frames2[j].contentWindow === ev.source){
          var f = frames2[j];
          if (d.open){
            if (f.getAttribute('data-sm-prev') === null){
              f.setAttribute('data-sm-prev', f.getAttribute('style') || '');
            }
            document.documentElement.classList.add('sm-modal-active');
            f.classList.add('sm-active');
            f.style.position='fixed'; f.style.top='0'; f.style.left='0';
            f.style.width='100vw'; f.style.height='100vh';
            f.style.right='auto'; f.style.bottom='auto'; f.style.margin='0';
            f.style.border='0'; f.style.borderRadius='0';
            f.style.background='transparent'; f.style.minHeight='0';
            f.style.zIndex='2147483000';
          } else {
            f.setAttribute('style', f.getAttribute('data-sm-prev') || '');
            f.removeAttribute('data-sm-prev');
            f.classList.remove('sm-active');
            document.documentElement.classList.remove('sm-modal-active');
          }
          window.parent.postMessage({type:'sm-modal-overlay', open: d.open}, window.location.origin);
          break;
        }
      }
      return;
    }
    if (d.type !== 'ops-frame-height' || !Number.isFinite(d.height) || d.height <= 0) return;
    var frames = document.querySelectorAll('.sm-editor-frame');
    for (var i=0;i<frames.length;i++){
      if (frames[i].contentWindow === ev.source){
        if (frames[i].classList.contains('sm-active')) break;
        frames[i].style.height = Math.ceil(d.height) + 'px';
        break;
      }
    }
  });
  var form = document.getElementById('smForm');
  var submitting = false;
  function visibleEditorFrames(){
    return Array.prototype.filter.call(document.querySelectorAll('.sm-editor-frame'), function(f){
      var block = f.closest('.sm-msg');
      return block && block.style.display !== 'none';
    });
  }
  function flushEditors(done){
    var frames = visibleEditorFrames();
    var i = 0;
    function next(){
      if (i >= frames.length){ done(); return; }
      var f = frames[i++];
      var acked = false;
      function settle(){ if (acked) return; acked = true; clearTimeout(timer); window.removeEventListener('message', onMsg); next(); }
      function onMsg(ev){
        if (!ev.data || ev.data.type !== 'sm-flushed') return;
        if (ev.source && f.contentWindow && ev.source !== f.contentWindow) return;
        settle();
      }
      var timer = setTimeout(settle, 2500);
      window.addEventListener('message', onMsg);
      try { f.contentWindow.postMessage({type:'sm-flush'}, window.location.origin); }
      catch (e) { settle(); }
    }
    next();
  }
  if (form) form.addEventListener('submit', function(ev){
    if (submitting) return;
    ev.preventDefault();
    flushEditors(function(){ submitting = true; form.submit(); });
  });
})();
</script>
"""


def service_monitor_config_html(mode, endpoint_id, token, draft, error):
    error_html = f'<div class="error">{h(error)}</div>' if error else ""
    monitor_type = str(draft.get("monitor_type") or "ping")
    type_options = "".join(
        f'<option value="{h(t)}"{" selected" if monitor_type == t else ""}>{h(SERVICE_MONITOR_TYPE_LABELS[t])}</option>'
        for t in SERVICE_MONITOR_TYPES
    )
    fail_selected = {str(x) for x in (draft.get("http_fail_codes") or [])}
    fail_choices = [
        ("noresponse", "No response (connection failed / timeout)"),
        ("4xx", "All 4xx client errors"),
        ("5xx", "All 5xx server errors"),
    ] + [(str(c), f"HTTP {c}") for c in SERVICE_MONITOR_HTTP_CODE_CHOICES]
    fail_rows = "".join(
        f'<label class="md-checkbox-container"><input type="checkbox" name="http_fail_codes" value="{h(value)}"'
        f'{" checked" if value in fail_selected else ""}><span class="md-checkmark"></span>'
        f'<span class="md-checkbox-text">{h(label)}</span></label>'
        for value, label in fail_choices
    )
    interval = h(draft.get("check_interval") or SERVICE_MONITOR_DEFAULT_INTERVAL)
    retries = h(draft.get("retries") if draft.get("retries") not in (None, "") else SERVICE_MONITOR_DEFAULT_RETRIES)
    wait_for_up = h(draft.get("wait_for_up") if draft.get("wait_for_up") not in (None, "") else SERVICE_MONITOR_DEFAULT_WAIT_FOR_UP)
    disabled_checked = " checked" if str(draft.get("disabled")) == "1" else ""
    uk_monitor = str(draft.get("uk_monitor") or "")
    uk_monitor_option = f'<option value="{h(uk_monitor)}" selected>{h(uk_monitor)}</option>' if uk_monitor else ""
    down_checked = " checked" if str(draft.get("down_enabled")) == "1" else ""
    up_checked = " checked" if str(draft.get("up_enabled")) == "1" else ""
    if mode == "edit":
        editor_base = (
            f"/admin/endpoint-action-frame?module=servicemonitor&amp;action=edit"
            f"&amp;id={h(endpoint_id)}&amp;view=editor"
        )
    else:
        editor_base = (
            f"/admin/endpoint-form-frame?module=servicemonitor&amp;type=monitor"
            f"&amp;view=editor&amp;token={h(token)}"
        )
    submit_label = "Save Monitor" if mode == "edit" else "Add Service Monitor"
    api_key_note = "Leave blank to keep the current key." if (mode == "edit" and draft.get("uk_api_key")) else ""
    endpoint_hidden = f'<input type="hidden" name="endpoint_id" value="{h(endpoint_id)}">' if endpoint_id else ""
    body = f"""{error_html}<form method="post" class="grid form-surface" id="smForm">
<input type="hidden" name="token" value="{h(token)}">
{endpoint_hidden}
<div class="row"><label>Name <span style="color:#C62828">*</span></label><input class="control" name="name" value="{h(draft.get("name"))}" required></div>
<div class="row"><label>Monitor Type</label><select class="control short-control" name="monitor_type" id="smType">{type_options}</select></div>
<div class="row sm-field sm-host" id="smHostRow"><label>Host</label><input class="control" name="host" id="smHost" value="{h(draft.get("host"))}" placeholder="ex: 192.168.1.10 or host.example.com"></div>
<div class="row sm-field sm-port" id="smPortRow"><label>Port</label><input class="control short-control" name="port" id="smPort" value="{h(draft.get("port"))}" inputmode="numeric" placeholder="ex: 5060"></div>
<div class="row sm-field sm-http" id="smUrlRow"><label>URL</label><input class="control" name="http_url" id="smUrl" value="{h(draft.get("http_url"))}" placeholder="ex: https://example.com/health"></div>
<div class="row sm-field sm-http" id="smFailRow"><label>Failure conditions</label><details class="dropdown-checklist"><summary>Select failure responses</summary><div class="dropdown-panel">{fail_rows}</div></details><span class="hint">The service is down when a check matches any selected condition.</span></div>
<div class="row sm-field sm-uk" id="smUkBaseRow"><label>Uptime Kuma URL</label><input class="control" name="uk_base_url" id="smUkBase" value="{h(draft.get("uk_base_url"))}" placeholder="ex: https://kuma.example.com"></div>
<div class="row sm-field sm-uk" id="smUkKeyRow"><label>API Key</label><input class="control" type="password" name="uk_api_key" id="smUkKey" value="" placeholder="Uptime Kuma API key" autocomplete="new-password"><span class="hint">{h(api_key_note)}</span></div>
<div class="row sm-field sm-uk" id="smUkLoadRow"><button type="button" class="button" id="smUkLoad">Load monitors</button> <span class="hint" id="smUkStatus"></span></div>
<div class="row sm-field sm-uk" id="smUkMonitorRow"><label>Monitor</label><select class="control" name="uk_monitor" id="smUkMonitor">{uk_monitor_option}</select></div>
<div class="row"><label>Check interval (seconds)</label><input class="control short-control" type="number" name="check_interval" value="{interval}" min="{SERVICE_MONITOR_MIN_INTERVAL}" max="{SERVICE_MONITOR_MAX_INTERVAL}" required></div>
<div class="row"><label>Retries</label><input class="control short-control" type="number" name="retries" value="{retries}" min="{SERVICE_MONITOR_MIN_RETRIES}" max="{SERVICE_MONITOR_MAX_RETRIES}" required><span class="hint">Grace period before marking the monitor offline (0\u2013{SERVICE_MONITOR_MAX_RETRIES} failed checks).</span></div>
<div class="row"><label>Wait for Up (seconds)</label><input class="control short-control" type="number" name="wait_for_up" value="{wait_for_up}" min="{SERVICE_MONITOR_MIN_WAIT_FOR_UP}" max="{SERVICE_MONITOR_MAX_WAIT_FOR_UP}" required><span class="hint">Wait this long after recovery and re-check before sending an up alert (0 = immediate).</span></div>
<label class="md-checkbox-container"><input type="checkbox" name="disabled" value="1"{disabled_checked}><span class="md-checkmark"></span><span class="md-checkbox-text">Disabled \u2014 pause checking and alerts for this monitor</span></label>
<div class="sm-section">
<label class="md-checkbox-container"><input type="checkbox" name="down_enabled" value="1" id="smDownEnabled"{down_checked}><span class="md-checkmark"></span><span class="md-checkbox-text">Monitor down message</span></label>
<div class="sm-msg" id="smDownBlock"><iframe class="sm-editor-frame" data-dir="down" title="Monitor down message" src="{editor_base}&amp;direction=down" scrolling="no"></iframe></div>
</div>
<div class="sm-section">
<label class="md-checkbox-container"><input type="checkbox" name="up_enabled" value="1" id="smUpEnabled"{up_checked}><span class="md-checkmark"></span><span class="md-checkbox-text">Monitor up message</span></label>
<div class="sm-msg" id="smUpBlock"><iframe class="sm-editor-frame" data-dir="up" title="Monitor up message" src="{editor_base}&amp;direction=up" scrolling="no"></iframe></div>
</div>
<button class="button" type="submit" name="action" value="save">{h(submit_label)}</button>
</form>
"""
    return body + SERVICE_MONITOR_CONFIG_SCRIPT


def service_monitor_message_editor_html(direction, token, draft, user, error):
    from srv.web import app as webapp
    from srv.web.pages.messages.form_common import (
        MESSAGE_FORM_SCRIPT,
        MESSAGE_FORM_STYLE,
        audio_transfer_html,
        message_expiration_field_html,
        message_icon_field_html,
        message_variable_field_html,
        message_variable_guide_html,
        vendor_specific_editor_html,
    )

    msg = draft.get(direction) or {}
    short = str(msg.get("shortmessage") or "")
    longmsg = str(msg.get("longmessage") or "")
    icon = str(msg.get("icon") or "")
    color = str(msg.get("color") or "")
    audio_sel = list(msg.get("audio") or [])
    priority = str(msg.get("priority") or "Normal")
    expires = str(msg.get("expires") or "manual")
    vendor = str(msg.get("vendor_specific") or "")
    disable_all_recipients = all_recipients_disabled()
    send_all = str(msg.get("send_all")) == "1" and not disable_all_recipients
    sel_groups = {str(g) for g in (msg.get("groups") or [])}
    try:
        group_rows = webapp.filter_group_rows_for_user(
            user, webapp.query_all("SELECT id, name FROM `groups` ORDER BY name ASC, id ASC")
        )
    except Exception:
        group_rows = []
    rows_html = ""
    for group in group_rows:
        gid = str(group.get("id") or "").strip()
        if not gid:
            continue
        rows_html += (
            f'<label class="md-checkbox-container"><input type="checkbox" name="groups[]" value="{h(gid)}" '
            f'class="group-checkbox"{" disabled" if send_all else ""}{" checked" if gid in sel_groups else ""}>'
            f'<span class="md-checkmark"></span><span class="text">{h(group.get("name") or gid)}</span></label>'
        )
    if not rows_html:
        rows_html = '<p class="help-text">No groups are available.</p>'
    try:
        expiration_messages = webapp.query_all(
            "SELECT messageid, name FROM messages ORDER BY name ASC, messageid ASC"
        )
    except Exception:
        expiration_messages = []
    transfer = audio_transfer_html(webapp.audio_files(), audio_sel)
    vendor_html = vendor_specific_editor_html(current_vendor_specific=vendor, context={"mode": "message_custom"})
    color_default = "#" + color if re.fullmatch(r"[A-Fa-f0-9]{6}", color or "") else "#000000"
    variable_fields = message_variable_field_html(
        "shortmessage",
        "Short Message",
        f'<input type="text" name="shortmessage" id="shortmessage" class="form-control" value="{h(short)}">',
        "",
    ) + message_variable_field_html(
        "longmessage",
        "Long Message",
        f'<textarea name="longmessage" id="longmessage" class="form-control textarea-long" rows="7" wrap="soft">{h(longmsg)}</textarea>',
        "",
    )
    error_html = f'<div class="error">{h(error)}</div>' if error else ""
    direction_js = json.dumps(direction)
    priority_options = "".join(
        f'<option value="{h(p)}"{" selected" if priority == p else ""}>{h(p)}</option>'
        for p in SERVICE_MONITOR_PRIORITIES
    )
    all_recipient_option = "" if disable_all_recipients else f'<label class="md-checkbox-container"><input type="checkbox" name="send_all" id="send_all" value="1" onchange="toggleRecipients()"{" checked" if send_all else ""}><span class="md-checkmark"></span><span class="text" style="font-weight:bold;color:var(--ops-accent);">All Recipients</span></label>'
    return f"""<link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css" rel="stylesheet"/>
<style>{MESSAGE_FORM_STYLE}
body,html{{overflow:visible;height:auto;}}
.btn-send{{background:#2E7D32;color:#FFF;border:none;padding:10px 16px;border-radius:6px;font-size:14px;cursor:pointer;}}
.btn-cancel{{background:none;border:none;color:#777;cursor:pointer;font-size:14px;text-decoration:underline;}}
.custom-form-actions{{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-top:10px;}}
html.sm-modal-active,html.sm-modal-active body{{background:transparent !important;overflow:hidden !important;}}
html.sm-modal-active body>*{{visibility:hidden !important;}}
html.sm-modal-active .message-variable-modal.open,
html.sm-modal-active .message-variable-modal-backdrop.open,
html.sm-modal-active .audio-block-modal.open,
html.sm-modal-active .audio-block-modal-backdrop.open,
html.sm-modal-active .message-icon-picker-modal.open,
html.sm-modal-active .message-icon-picker-backdrop.open{{visibility:visible !important;}}
</style>
<div style="padding:16px;box-sizing:border-box;">
<div class="info-card">
{error_html}
<form method="post" id="smMsgForm">
<input type="hidden" name="token" value="{h(token)}">
<input type="hidden" name="direction" value="{h(direction)}">
<div class="form-group">
<label class="main-label">Recipients</label>
<div class="checkbox-row">
{all_recipient_option}
{rows_html}
</div>
</div>
<div id="audio-fields" class="form-group">
<label class="main-label">Audio</label>
{transfer}
</div>
<div id="visual-fields">
{variable_fields}
{message_icon_field_html(icon)}
<div class="form-group"><label class="main-label">Color</label>
<div class="color-picker-container">
<input type="color" id="colorPicker" value="{h(color_default)}" class="color-picker-input">
<input type="text" name="color" id="colorHex" class="form-control" style="width:150px;" placeholder="000000" maxlength="6" value="{h(color)}">
</div></div>
</div>
{message_expiration_field_html(expiration_messages, expires, include_on_up=(direction == "down"))}
<div class="form-group"><label class="main-label" for="priority">Priority</label>
<select name="priority" id="priority" class="form-control">{priority_options}</select></div>
{vendor_html}
</form>
</div>
{message_variable_guide_html('<button type="button" class="message-variable-choice" onclick="openVariableWizard(&#39;monitorname&#39;)">Monitor Name</button><button type="button" id="messageVariableStatusChoice" class="message-variable-choice" onclick="openVariableWizard(&#39;status&#39;)">Status</button>')}
</div>
<script>{MESSAGE_FORM_SCRIPT}
function toggleRecipients(){{
  var allInput = document.getElementById('send_all');
  var all = !!(allInput && allInput.checked);
  document.querySelectorAll('.group-checkbox').forEach(function(cb){{ cb.disabled = all; if (all) cb.checked = false; }});
}}
toggleRecipients();
(function(){{
  var DIR = {direction_js};
  var form = document.getElementById('smMsgForm');
  if (!form) return;
  function saveNow(){{
    var fd = new FormData(form);
    fd.set('action', 'autosave_message_' + DIR);
    return fetch(window.location.href, {{method:'POST', body: fd, credentials:'same-origin'}});
  }}
  window.addEventListener('message', function(ev){{
    if (!ev.data || ev.data.type !== 'sm-flush') return;
    function ack(){{ if (window.parent && window.parent !== window) window.parent.postMessage({{type:'sm-flushed', direction: DIR}}, window.location.origin); }}
    saveNow().then(ack, ack);
  }});
}})();
(function(){{
  var SELECTORS = ['.message-variable-modal','.message-variable-modal-backdrop','.audio-block-modal','.audio-block-modal-backdrop','.message-icon-picker-modal','.message-icon-picker-backdrop'];
  var query = SELECTORS.map(function(s){{ return s + '.open'; }}).join(',');
  var lastOpen = false;
  function check(){{
    var open = !!document.querySelector(query);
    if (open === lastOpen) return;
    lastOpen = open;
    try {{ document.documentElement.classList.toggle('sm-modal-active', open); }} catch(e){{}}
    window.parent.postMessage({{type:'sm-modal-overlay', open: open}}, window.location.origin);
  }}
  var obs = new MutationObserver(check);
  obs.observe(document.documentElement, {{attributes:true, subtree:true, attributeFilter:['class']}});
}})();
</script>"""


class BuiltinServiceMonitorWeb:
    def forms(self):
        return {
            "monitor": {"label": SERVICE_MONITOR_NAME, "description": SERVICE_MONITOR_DESCRIPTION},
        }

    def _handle(self, mode, endpoint_id, request, page, user):
        ensure_servicemonitor_schema()
        row = None
        row_id = None
        if mode == "edit":
            kind, _, row_id = str(endpoint_id or "").partition("-")
            if kind != "monitor" or not row_id.isdigit():
                return page("Endpoint Action", "<h1>Invalid endpoint action</h1>", "endpoints", user, status=400)
            row = service_monitor_row(row_id)
            if not row:
                return page("Endpoint Action", "<h1>Endpoint not found</h1>", "endpoints", user, status=404)
            token = f"edit-monitor-{row_id}"
        view = str(request.args.get("view") or "").strip().lower()
        direction = str(request.args.get("direction") or "down").strip().lower()
        if direction not in ("down", "up"):
            direction = "down"
        if request.method == "GET":
            if view == "editor":
                if mode == "new":
                    token = str(request.args.get("token") or "").strip() or uuid.uuid4().hex
                    draft = service_monitor_load_draft(token)
                    if draft is None:
                        draft = service_monitor_draft_defaults()
                        service_monitor_save_draft(token, draft)
                else:
                    draft = service_monitor_load_draft(token)
                    if draft is None:
                        draft = service_monitor_draft_from_row(row)
                        service_monitor_save_draft(token, draft)
                body = service_monitor_message_editor_html(direction, token, draft, user, "")
                return page(SERVICE_MONITOR_NAME, body, "endpoints", user)
            if mode == "edit":
                draft = service_monitor_draft_from_row(row)
            else:
                token = uuid.uuid4().hex
                draft = service_monitor_draft_defaults()
            service_monitor_save_draft(token, draft)
            body = service_monitor_config_html(mode, endpoint_id, token, draft, "")
            return page(SERVICE_MONITOR_NAME, sip_form_frame(body), "endpoints", user)
        form = request.form
        if mode == "new":
            token = str(form.get("token") or "").strip() or uuid.uuid4().hex
        draft = service_monitor_load_draft(token)
        if draft is None:
            draft = service_monitor_draft_from_row(row) if mode == "edit" else service_monitor_draft_defaults()
        action = str(form.get("action") or "save").strip()
        if action in ("autosave_message_down", "autosave_message_up"):
            msg_dir = "down" if action.endswith("down") else "up"
            draft[msg_dir] = service_monitor_collect_message(form)
            service_monitor_save_draft(token, draft)
            return page(SERVICE_MONITOR_NAME, "ok", "endpoints", user)
        service_monitor_collect_config(draft, form)
        service_monitor_save_draft(token, draft)
        try:
            values = service_monitor_row_values_from_draft(draft)
        except ValueError as exc:
            body = service_monitor_config_html(mode, endpoint_id, token, draft, str(exc))
            return page(SERVICE_MONITOR_NAME, sip_form_frame(body), "endpoints", user)
        if mode == "edit":
            service_monitor_update(row_id, values)
        else:
            service_monitor_insert(values)
        service_monitor_delete_draft(token)
        return page("Endpoint Saved", SERVICE_MONITOR_SUCCESS_REDIRECT, "endpoints", user)

    def render_form(self, form_type, request, conn_factory, page, user):
        ensure_servicemonitor_schema()
        return self._handle("new", None, request, page, user)

    def render_action(self, action, endpoint_id, request, conn_factory, page, user):
        ensure_servicemonitor_schema()
        kind, _, row_id = str(endpoint_id or "").partition("-")
        if action not in {"edit", "delete"} or kind != "monitor" or not row_id.isdigit():
            return page("Endpoint Action", "<h1>Invalid endpoint action</h1>", "endpoints", user, status=400)
        row = service_monitor_row(row_id)
        if not row:
            return page("Endpoint Action", "<h1>Endpoint not found</h1>", "endpoints", user, status=404)
        if action == "delete":
            if request.method == "POST":
                sip_execute(f"DELETE FROM `{SERVICE_MONITOR_TABLE}` WHERE id=%s", (row_id,))
                service_monitor_delete_draft(f"edit-monitor-{row_id}")
                return page("Endpoint Saved", SERVICE_MONITOR_SUCCESS_REDIRECT, "endpoints", user)
            body = (
                '<form method="post" class="grid surface">'
                f'<p class="meta">Delete {h(row.get("name") or endpoint_id)}?</p>'
                '<button class="danger" type="submit">Delete Endpoint</button></form>'
            )
            return page("Endpoint Action", sip_form_frame(body), "endpoints", user)
        return self._handle("edit", endpoint_id, request, page, user)

    def render_settings(self, request, conn_factory, page, user):
        return page(
            SERVICE_MONITOR_NAME,
            "<p>No additional settings are required for Service Monitor.</p>",
            "endpoints",
            user,
        )


def service_monitor_all_group_rows():
    try:
        return sip_query_all("SELECT `id`, `name` FROM `groups` ORDER BY `name` ASC, `id` ASC")
    except Exception as exc:
        log(f"service monitor group list error: {exc}")
        return []


def service_monitor_all_groups_value():
    ids = [str(row.get("id") or "").strip() for row in service_monitor_all_group_rows() if str(row.get("id") or "").strip()]
    return ".".join(ids)


class BuiltinServiceMonitorModule:
    def __init__(self):
        self.stop_event = threading.Event()
        self.inflight = set()
        self.inflight_lock = threading.Lock()
        self.seen_online = set()
        self.seen_online_lock = threading.Lock()
        self.boot_monotonic = time.monotonic()
        try:
            ensure_servicemonitor_schema()
            sip_execute(
                f"UPDATE `{SERVICE_MONITOR_TABLE}` SET `last_state`='unchecked', `last_checked`=NULL, `fail_count`=0"
            )
        except Exception as exc:
            log(f"service monitor init error: {exc}")
        self._clear_stale_monitor_broadcasts()
        self.thread = threading.Thread(target=self._poll_loop, daemon=True)
        self.thread.start()

    def _clear_stale_monitor_broadcasts(self):
        try:
            from broadcasts import list_active_broadcasts, mark_active_broadcast_delivery

            removed = 0
            for record in list_active_broadcasts(limit=5000):
                if str(record.get("sender") or "").strip() != SERVICE_MONITOR_NAME:
                    continue
                rid = str(record.get("id") or "").strip()
                if not rid:
                    continue
                request_active_broadcast_stop(rid)
                mark_active_broadcast_delivery(rid, "expired")
                removed += 1
            try:
                sip_execute(f"UPDATE `{SERVICE_MONITOR_TABLE}` SET `down_broadcast_id`=NULL")
            except Exception as exc:
                log(f"service monitor boot down-broadcast clear error: {exc}")
            if removed:
                log(f"service monitor boot cleanup removed {removed} stale monitor broadcast(s)")
        except Exception as exc:
            log(f"service monitor boot cleanup error: {exc}")

    def get_endpoint_status(self):
        return get_service_monitor_endpoint_status()

    def handle_dispatch(self, action, stream_id, msg_id, sub_targets, metadata=None):
        if action in {"prepare_audio", "prepare_livepage"}:
            mark_ready(SERVICE_MONITOR_MODULE, stream_id)

    def _poll_loop(self):
        while not self.stop_event.is_set():
            try:
                self._tick()
            except Exception as exc:
                log(f"service monitor poll error: {exc}")
            self.stop_event.wait(2.0)

    def _tick(self):
        try:
            rows = service_monitor_rows()
        except Exception as exc:
            log(f"service monitor rows error: {exc}")
            return
        now = datetime.now()
        for row in rows:
            if int(row.get("disabled") or 0):
                continue
            row_id = str(row.get("id"))
            interval = int(row.get("check_interval") or SERVICE_MONITOR_DEFAULT_INTERVAL)
            last_checked = row.get("last_checked")
            due = True
            if last_checked:
                try:
                    lc = last_checked if isinstance(last_checked, datetime) else datetime.fromisoformat(str(last_checked))
                    due = (now - lc).total_seconds() >= interval
                except Exception:
                    due = True
            if not due:
                continue
            with self.inflight_lock:
                if row_id in self.inflight:
                    continue
                self.inflight.add(row_id)
            threading.Thread(target=self._run_check, args=(dict(row),), daemon=True).start()

    def _store_state(self, row_id, state, checked_at, detail, fail_count):
        try:
            sip_execute(
                f"UPDATE `{SERVICE_MONITOR_TABLE}` SET `last_state`=%s, `last_checked`=%s, "
                f"`last_error`=%s, `fail_count`=%s WHERE id=%s",
                (state, checked_at, str(detail or "")[:2000], int(fail_count), row_id),
            )
        except Exception as exc:
            log(f"service monitor state update error id={row_id}: {exc}")

    def _store_down_broadcast(self, row_id, broadcast_id):
        try:
            sip_execute(
                f"UPDATE `{SERVICE_MONITOR_TABLE}` SET `down_broadcast_id`=%s WHERE id=%s",
                (str(broadcast_id) if broadcast_id else None, row_id),
            )
        except Exception as exc:
            log(f"service monitor down-broadcast store error id={row_id}: {exc}")

    def _maybe_expire_down_broadcast(self, row):
        row_id = str(row.get("id"))
        broadcast_id = str(row.get("down_broadcast_id") or "").strip()
        expires = str(row.get("down_expires") or "")
        tokens = {t.strip().lower() for t in expires.split("|") if t.strip()}
        if broadcast_id and "onup" in tokens:
            try:
                from broadcasts import list_active_broadcasts, mark_active_broadcast_delivery

                related_ids = [broadcast_id]
                for record in list_active_broadcasts(limit=5000):
                    if str(record.get("source_broadcast_id") or "").strip() == broadcast_id:
                        child_id = str(record.get("id") or "").strip()
                        if child_id and child_id not in related_ids:
                            related_ids.append(child_id)
                for token in related_ids:
                    request_active_broadcast_stop(token)
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    with broadcast_delivery_lock:
                        still_running = any(t in broadcast_delivery_ids for t in related_ids)
                    if not still_running:
                        break
                    time.sleep(0.1)
                for token in related_ids:
                    mark_active_broadcast_delivery(token, "expired")
                log(f"service monitor down message stopped+auto-expired id={row_id} broadcast={broadcast_id}")
            except Exception as exc:
                log(f"service monitor down-broadcast expire error id={row_id}: {exc}")
        if broadcast_id:
            self._store_down_broadcast(row_id, None)

    def _run_check(self, row):
        row_id = str(row.get("id"))
        try:
            old_state = str(row.get("last_state") or "unchecked").strip().lower()
            fail_count = int(row.get("fail_count") or 0)
            retries = int(row.get("retries") or 0)
            wait_for_up = int(row.get("wait_for_up") or 0)
            try:
                is_up, detail, down_state = service_monitor_check_row(row)
            except Exception as exc:
                is_up, detail, down_state = False, str(exc) or "Probe error", "offline"
            now = datetime.now()
            detail_text = str(detail or "")[:2000]

            if is_up:
                if old_state in ("offline", "kuma_down") and wait_for_up > 0:
                    self.stop_event.wait(wait_for_up)
                    if self.stop_event.is_set():
                        return
                    try:
                        is_up2, detail2, _down2 = service_monitor_check_row(row)
                    except Exception as exc:
                        is_up2, detail2, _down2 = False, str(exc) or "Probe error", "offline"
                    if not is_up2:
                        self._store_state(row_id, old_state, datetime.now(), str(detail2 or detail_text), fail_count)
                        return
                    detail_text = str(detail2 or detail_text)[:2000]
                self._store_state(row_id, "online", datetime.now(), detail_text, 0)
                with self.seen_online_lock:
                    self.seen_online.add(row_id)
                if old_state in ("offline", "kuma_down"):
                    fresh = service_monitor_row(row_id) or row
                    had_down_alert = bool(str(fresh.get("down_broadcast_id") or "").strip())
                    self._maybe_expire_down_broadcast(fresh)
                    if had_down_alert and not int(fresh.get("disabled") or 0):
                        self.send_monitor_message(fresh, "up", detail_text)
                return

            fail_count += 1
            if old_state in ("online", "unchecked") and (time.monotonic() - self.boot_monotonic) < SERVICE_MONITOR_STARTUP_GRACE_SECONDS:
                self._store_state(row_id, old_state, now, detail_text, fail_count)
                return
            if fail_count <= retries and old_state in ("online", "unchecked"):
                self._store_state(row_id, old_state, now, detail_text, fail_count)
                return
            new_state = down_state or "offline"
            already_down = old_state in ("offline", "kuma_down")
            self._store_state(row_id, new_state, now, detail_text, fail_count)
            if already_down:
                return
            with self.seen_online_lock:
                confirmed_online = row_id in self.seen_online
            if confirmed_online:
                fresh = service_monitor_row(row_id) or row
                if not int(fresh.get("disabled") or 0):
                    broadcast_id = self.send_monitor_message(fresh, "down", detail_text)
                    self._store_down_broadcast(row_id, broadcast_id)
        finally:
            with self.inflight_lock:
                self.inflight.discard(row_id)

    def send_monitor_message(self, row, direction, status_message=""):
        if not int(row.get(f"{direction}_enabled") or 0):
            return
        shortmessage = str(row.get(f"{direction}_shortmessage") or "")
        longmessage = str(row.get(f"{direction}_longmessage") or "")
        audio_value = str(row.get(f"{direction}_audio") or "")
        has_text = bool(shortmessage.strip() or longmessage.strip())
        has_audio = bool(audio_value.strip())
        if not has_text and not has_audio:
            log(f"service monitor {direction} message skipped id={row.get('id')}: no content")
            return
        send_all_requested = int(row.get(f"{direction}_send_all") or 0)
        if send_all_requested and all_recipients_disabled():
            groups_value = str(row.get(f"{direction}_groups") or "").strip()
            log(f"service monitor {direction} ignored all-recipients target id={row.get('id')}")
        elif send_all_requested:
            groups_value = service_monitor_all_groups_value()
        else:
            groups_value = str(row.get(f"{direction}_groups") or "").strip()
        if not groups_value or groups_value == "0":
            log(f"service monitor {direction} message skipped id={row.get('id')}: no recipients")
            return
        msg_type = "text+audio" if (has_text and has_audio) else ("audio" if has_audio else "text")
        monitor_name = str(row.get("name") or SERVICE_MONITOR_NAME)
        status_text = str(status_message or "").strip()
        if not status_text:
            status_text = "Service is responding." if direction == "up" else "Service is not responding."
        values = {
            "name": monitor_name,
            "shortmessage": shortmessage if has_text else "",
            "longmessage": longmessage if has_text else "",
            "icon": str(row.get(f"{direction}_icon") or "") if has_text else "",
            "color": str(row.get(f"{direction}_color") or "") if has_text else "",
            "audio": audio_value,
            "priority": str(row.get(f"{direction}_priority") or "Normal"),
            "expires": str(row.get(f"{direction}_expires") or "manual"),
            "type": msg_type,
            "sender": SERVICE_MONITOR_NAME,
            "vendor_specific": str(row.get(f"{direction}_vendor_specific") or ""),
            "monitorname": monitor_name,
            "status": status_text,
        }
        try:
            ensure_message_vendor_schema()
            from broadcasts import (
                create_custom_broadcast,
                expire_any_message_rule_broadcasts,
                expire_message_rule_broadcasts,
            )

            conn = get_db_connection()
            try:
                with conn.cursor() as cur:
                    groups = validate_group_value(cur, groups_value)
                    broadcast_id, expires_rule = create_custom_broadcast(
                        cur, values, groups=groups, sender=SERVICE_MONITOR_NAME
                    )
                    if str(values.get("priority") or "").strip().lower() != "emergency":
                        expire_message_rule_broadcasts(cur, expires_rule, [broadcast_id], trigger_groups=groups)
                        expire_any_message_rule_broadcasts(cur, [broadcast_id], trigger_groups=groups)
                conn.commit()
                log(f"service monitor {direction} message sent id={row.get('id')} broadcast={broadcast_id}")
                return broadcast_id
            finally:
                conn.close()
        except Exception as exc:
            log(f"service monitor {direction} message send error id={row.get('id')}: {exc}")
        return None

    def receive_audio(self, chunk, stream_id):
        pass

    def end_stream(self, stream_id):
        pass

    def shutdown(self):
        self.stop_event.set()


def sound_card_output_config(row):
    try:
        config = json.loads((row or {}).get("config_json") or "{}")
        return config if isinstance(config, dict) else {}
    except Exception:
        return {}


def sound_card_standby_sources_for_display(value):
    if isinstance(value, (list, tuple)):
        items = list(value)
    else:
        text = str(value or "").strip()
        try:
            parsed = json.loads(text)
            items = parsed if isinstance(parsed, list) else [text]
        except (ValueError, TypeError):
            items = text.splitlines()
    sources = []
    for item in items:
        if isinstance(item, dict) and str(item.get("kind") or "network").strip().lower() == "linein":
            sources.append({"kind": "linein", "input_id": str(item.get("input_id") or ""), "fallback": str(item.get("fallback") or "unplugged"), "silence_seconds": item.get("silence_seconds", 30)})
        elif isinstance(item, dict):
            sources.append({"kind": "network", "address": str(item.get("address") or item.get("url") or "")})
        else:
            sources.append({"kind": "network", "address": str(item or "")})
    return sources


def sound_card_standby_fields_html(config):
    config = dict(config or {})
    mode = str(config.get("standby_mode") or "stop").strip().lower()
    if mode not in {"stop", "rebroadcast"}:
        mode = "stop"
    action = str(config.get("standby_msg_action") or "stop").strip().lower()
    if action not in MULTICAST_RTP_STANDBY_MSG_ACTIONS:
        action = "stop"
    priority = str(config.get("standby_msg_priority") or "Emergency").strip().title()
    if priority not in VALID_MESSAGE_PRIORITIES:
        priority = "Emergency"
    normal_sources = sound_card_standby_sources_for_display(config.get("standby_sources"))
    emergency_sources = sound_card_standby_sources_for_display(config.get("emergency_sources"))
    action_options = "".join(f'<option value="{value}"{" selected" if action == value else ""}>{label}</option>' for value, label in (("keep", "Keep rebroadcasting audio"), ("stop", "Stop audio"), ("silence", "Send silence frames"), ("emergency", "Switch to emergency streams")))
    priority_options = "".join(f'<option value="{value}"{" selected" if priority == value else ""}>{value}</option>' for value in ("Low", "Normal", "High", "Emergency"))
    amp_options = {key: multicast_rtp_gain_options(multicast_rtp_clean_gain(config.get(key), default)) for key, default in MULTICAST_RTP_AMP_DEFAULTS.items()}
    linein_amp_options = multicast_rtp_gain_options(multicast_rtp_clean_gain(config.get("amp_linein_broadcast"), MULTICAST_RTP_LINEIN_AMP_DEFAULT))
    mute_priority = str(config.get("mute_priority") or "High").strip().title()
    if mute_priority not in VALID_MESSAGE_PRIORITIES:
        mute_priority = "High"
    mute_options = "".join(f'<option value="{value}"{" selected" if mute_priority == value else ""}>{value}</option>' for value in ("Low", "Normal", "High", "Emergency"))
    linein_sources = sound_card_input_sources()
    normal_attr = h(json.dumps(normal_sources))
    emergency_attr = h(json.dumps(emergency_sources))
    return f'''<div class="sound-standby">
<div class="row"><label>On standby</label><div class="mdc-radio-group">
<label class="mdc-radio-row"><input class="mdc-radio-input" type="radio" name="standby_mode" value="stop"{" checked" if mode == "stop" else ""}><span class="mdc-radio-circle"></span><span class="mdc-radio-text"><span class="mdc-radio-title">Stop audio</span></span></label>
<label class="mdc-radio-row"><input class="mdc-radio-input" type="radio" name="standby_mode" value="rebroadcast"{" checked" if mode == "rebroadcast" else ""}><span class="mdc-radio-circle"></span><span class="mdc-radio-text"><span class="mdc-radio-title">Rebroadcast external source</span><span class="mdc-radio-desc">Play background audio while idle</span></span></label>
</div></div>
<div class="sound-standby-panel" id="soundStandbyPanel"{(' style="display:none"' if mode != "rebroadcast" else "")}>
<label>Background audio source</label><input type="hidden" name="standby_sources" id="soundStandbySources" value="{normal_attr}"><div class="stream-list" id="soundStandbyList"></div>
<div class="stream-priority-line"><select class="control short-control" name="standby_msg_action" id="soundStandbyAction">{action_options}</select><span id="soundStandbyKeep">during standby when a message is in effect</span><span id="soundStandbyThreshold">when a message of <select class="control short-control" name="standby_msg_priority" id="soundStandbyPriority">{priority_options}</select> priority <span id="soundStandbyOrHigher">or higher </span>is in effect while in standby</span></div>
<div class="sound-emergency" id="soundEmergencyPanel"{(' style="display:none"' if action != "emergency" or mode != "rebroadcast" else "")}><label>Emergency streams</label><input type="hidden" name="emergency_sources" id="soundEmergencySources" value="{emergency_attr}"><div class="stream-list" id="soundEmergencyList"></div></div>
<div class="amp-grid"><div class="amp-row"><span class="amp-label">Amplify audio</span><select class="control short-control" name="amp_master">{amp_options["amp_master"]}</select></div><div class="amp-row"><span class="amp-label">Amplify audio on page</span><select class="control short-control" name="amp_page">{amp_options["amp_page"]}</select></div>{bell_gain_field(config.get("amp_bell"))}<div class="amp-row"><span class="amp-label">Amplify audio on message</span><select class="control short-control" name="amp_message">{amp_options["amp_message"]}</select></div><div class="amp-row"><span class="amp-label">Amplify audio on line-in (Sound cards &amp; RTP input)</span><select class="control short-control" name="amp_linein_broadcast">{linein_amp_options}</select></div></div>
<div class="amp-mute-line"><label class="amp-check"><input type="checkbox" name="mute_priority_enabled" value="1"{" checked" if str(config.get("mute_priority_enabled") or "0") in {"1", "true", "yes", "on"} else ""}> Mute audio during broadcast of a message</label><select class="control short-control" name="mute_priority" id="soundMutePriority">{mute_options}</select><span>priority <span id="soundMutePriorityOrHigher">or higher </span></span></div>
</div></div><script>window.__OPS_LINEIN_SOURCES__={json.dumps(linein_sources)};</script>'''


def sound_card_standby_script():
    return r'''<style>
.sound-standby{display:grid;gap:10px;margin-top:12px}.sound-standby-panel,.sound-emergency{display:grid;gap:10px;border:1px solid #e6e8eb;border-radius:6px;padding:12px}.sound-standby .stream-row,.sound-emergency .stream-row{display:flex;align-items:center;gap:6px;flex-wrap:wrap;min-width:0}.sound-standby .stream-row select,.sound-standby .stream-row input,.sound-emergency .stream-row select,.sound-emergency .stream-row input{min-width:0;width:auto}.sound-standby .source-kind,.sound-emergency .source-kind{flex:0 0 112px;width:112px}.sound-standby .stream-url,.sound-emergency .stream-url{flex:1 1 160px;width:auto;min-width:130px}.sound-standby .source-linein,.sound-standby .source-fallback,.sound-emergency .source-linein,.sound-emergency .source-fallback{flex:1 1 150px;width:auto;min-width:130px}.sound-standby .source-silence,.sound-emergency .source-silence{flex:1 1 165px;width:165px;min-width:130px}.sound-standby .stream-list,.sound-emergency .stream-list{display:grid;gap:8px}.sound-standby .stream-row .drag-handle,.sound-emergency .stream-row .drag-handle{flex:0 0 16px;cursor:grab;color:#9aa0a6;padding:0 2px}.sound-standby .icon-btn,.sound-emergency .icon-btn{flex:0 0 auto;background:transparent;border:0;padding:2px 4px;color:#5f6368;cursor:pointer}.sound-standby .icon-btn.trash,.sound-emergency .icon-btn.trash{color:#C62828}.sound-standby .icon-btn:disabled,.sound-emergency .icon-btn:disabled{opacity:.35}.stream-priority-line,.amp-mute-line{display:flex;flex-wrap:wrap;align-items:center;gap:8px}.amp-grid{display:grid;gap:8px}.amp-row{display:flex;align-items:center;justify-content:space-between;gap:12px}.amp-row select{width:auto;min-width:120px}.amp-check{display:inline-flex;align-items:center;gap:6px}.mdc-radio-group{display:grid;gap:2px}.mdc-radio-row{display:flex;align-items:flex-start;gap:10px;padding:8px;border-radius:6px;cursor:pointer;position:relative}.mdc-radio-row:hover{background:rgba(25,118,210,.06)}.mdc-radio-input{position:absolute;opacity:0;width:0;height:0;margin:0}.mdc-radio-circle{flex:0 0 auto;position:relative;width:20px;height:20px;margin-top:1px;border:2px solid #5f6368;border-radius:50%;box-sizing:border-box;transition:border-color .15s ease}.mdc-radio-circle::after{content:"";position:absolute;top:50%;left:50%;width:10px;height:10px;border-radius:50%;background:var(--ops-accent);transform:translate(-50%,-50%) scale(0);transition:transform .15s ease}.mdc-radio-input:checked + .mdc-radio-circle{border-color:var(--ops-accent)}.mdc-radio-input:checked + .mdc-radio-circle::after{transform:translate(-50%,-50%) scale(1)}.mdc-radio-input:focus-visible + .mdc-radio-circle{box-shadow:0 0 0 4px color-mix(in srgb,var(--ops-accent) 24%,transparent)}.mdc-radio-text{display:flex;flex-direction:column;line-height:1.35}.mdc-radio-desc{color:#5f6368;font-size:.82em}@media(prefers-color-scheme:dark){.mdc-radio-row:hover{background:color-mix(in srgb,var(--ops-accent) 14%,transparent)}.mdc-radio-circle{border-color:#aaa}.mdc-radio-desc{color:#aaa}}@media(max-width:800px){.sound-standby .stream-url,.sound-emergency .stream-url{flex-basis:180px}.sound-standby .source-fallback,.sound-emergency .source-fallback{flex-basis:180px}}
</style><script>(function(){var lineins=window.__OPS_LINEIN_SOURCES__||[],max=250,placeholder="https://radio.example.com/stream.mp3, rtp://239.255.0.1:2000",up="▴",down="▾",trash="🗑";function esc(v){return String(v==null?"":v).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/\"/g,"&quot;");}function setup(listId,hiddenId){var list=document.getElementById(listId),hidden=document.getElementById(hiddenId),items=[];try{items=JSON.parse(hidden.value||"[]");}catch(e){}if(!Array.isArray(items))items=[];items=items.map(function(x){if(typeof x==="string")return{kind:"network",address:x};if(x&&x.kind==="linein")return{kind:"linein",input_id:String(x.input_id||""),device_id:String(x.device_id||""),fallback:x.fallback||"unplugged",silence_seconds:x.silence_seconds||30};return{kind:"network",address:x&&(x.address||x.url)||""};});if(!items.length)items=[{kind:"network",address:""}];function sync(){hidden.value=JSON.stringify(items.filter(function(x){return x.kind==="linein"||!!String(x.address||"").trim();}));}function render(){list.innerHTML=items.map(function(x,i){var line=x.kind==="linein",opts='<option value="" disabled'+(!x.input_id?' selected':'')+'>Select Line-in</option>'+lineins.map(function(d){return'<option value="'+esc(d.id)+'" data-device="'+esc(d.device_id||"")+'"'+(String(d.id)===String(x.input_id)?" selected":"")+'>'+esc(d.name)+'</option>';}).join("");return'<div class="stream-row" data-i="'+i+'"><span class="drag-handle" draggable="true">☰</span><select class="source-kind"><option value="network"'+(!line?" selected":"")+'>Network</option><option value="linein"'+(line?" selected":"")+'>Line-in</option></select><input class="control stream-url" value="'+esc(x.address||"")+'" placeholder="'+placeholder+'"'+(line?' style="display:none"':'')+'><select class="control source-linein"'+(!line?' style="display:none"':' required')+'>'+opts+'</select><select class="control source-fallback"'+(!line?' style="display:none"':'')+'><option value="unplugged"'+(x.fallback!=="silence"?" selected":"")+'>Use next on unplugged</option><option value="silence"'+(x.fallback==="silence"?" selected":"")+'>Use next on silence</option></select><input class="control source-silence" type="number" min="1" max="86400" value="'+esc(x.silence_seconds||30)+'" placeholder="Minimum silence threshold (seconds)"'+(!line||x.fallback!=="silence"?' style="display:none"':'')+'><button type="button" class="icon-btn" data-a="add">+</button><button type="button" class="icon-btn" data-a="up"'+(!i?' disabled':'')+'>'+up+'</button><button type="button" class="icon-btn" data-a="down"'+(i===items.length-1?' disabled':'')+'>'+down+'</button><button type="button" class="icon-btn trash" data-a="remove">'+trash+'</button></div>';}).join("");sync();}list.addEventListener("click",function(e){var b=e.target.closest("button[data-a]");if(!b)return;var row=b.closest(".stream-row"),i=Number(row.dataset.i),a=b.dataset.a;if(a==="add"&&items.length<max)items.splice(i+1,0,{kind:"network",address:""});else if(a==="remove"){items.splice(i,1);if(!items.length)items=[{kind:"network",address:""}];}else if(a==="up"&&i)items.splice(i-1,0,items.splice(i,1)[0]);else if(a==="down"&&i<items.length-1)items.splice(i+1,0,items.splice(i,1)[0]);render();});list.addEventListener("change",function(e){var i=Number(e.target.closest(".stream-row").dataset.i),x=items[i];if(e.target.classList.contains("source-kind"))items[i]=e.target.value==="linein"?{kind:"linein",input_id:"",device_id:"",fallback:"unplugged",silence_seconds:30}:{kind:"network",address:""};else if(e.target.classList.contains("source-linein")){x.input_id=e.target.value;x.device_id=e.target.options[e.target.selectedIndex].getAttribute("data-device")||"";}else if(e.target.classList.contains("source-fallback"))x.fallback=e.target.value;render();});var dragIndex=null;list.addEventListener("dragstart",function(e){var handle=e.target.closest(".drag-handle");if(!handle){e.preventDefault();return;}dragIndex=Number(handle.closest(".stream-row").dataset.i);e.dataTransfer.effectAllowed="move";});list.addEventListener("dragover",function(e){e.preventDefault();});list.addEventListener("drop",function(e){e.preventDefault();var row=e.target.closest(".stream-row");if(!row||dragIndex===null)return;var target=Number(row.dataset.i),moved=items.splice(dragIndex,1)[0];items.splice(target,0,moved);dragIndex=null;render();});list.addEventListener("dragend",function(){dragIndex=null;render();});list.addEventListener("input",function(e){var i=Number(e.target.closest(".stream-row").dataset.i);if(e.target.classList.contains("stream-url"))items[i].address=e.target.value;if(e.target.classList.contains("source-silence"))items[i].silence_seconds=e.target.value;sync();});render();}setup("soundStandbyList","soundStandbySources");setup("soundEmergencyList","soundEmergencySources");var panel=document.getElementById("soundStandbyPanel"),emergency=document.getElementById("soundEmergencyPanel"),action=document.getElementById("soundStandbyAction"),keep=document.getElementById("soundStandbyKeep"),threshold=document.getElementById("soundStandbyThreshold"),standbyPriority=document.getElementById("soundStandbyPriority"),mutePriority=document.getElementById("soundMutePriority"),standbyOrHigher=document.getElementById("soundStandbyOrHigher"),muteOrHigher=document.getElementById("soundMutePriorityOrHigher");function update(){var mode=document.querySelector("input[name=standby_mode]:checked").value,a=action.value;panel.style.display=mode==="rebroadcast"?"grid":"none";emergency.style.display=mode==="rebroadcast"&&a==="emergency"?"grid":"none";keep.style.display=a==="keep"?"inline":"none";threshold.style.display=a==="keep"?"none":"inline";standbyOrHigher.style.display=standbyPriority.value==="Emergency"?"none":"inline";muteOrHigher.style.display=mutePriority.value==="Emergency"?"none":"inline";}document.querySelectorAll("input[name=standby_mode]").forEach(function(r){r.addEventListener("change",update);});action.addEventListener("change",update);standbyPriority.addEventListener("change",update);mutePriority.addEventListener("change",update);update();})();</script>'''


def sound_card_output_config_from_request(request):
    mode = multicast_rtp_clean_standby_mode(request.form.get("standby_mode"))
    if mode == "silence":
        mode = "stop"
    sources = multicast_rtp_clean_source_list(request.form.get("standby_sources"))
    emergency = multicast_rtp_clean_source_list(request.form.get("emergency_sources"))
    action = multicast_rtp_clean_msg_action(request.form.get("standby_msg_action"))
    if mode == "rebroadcast" and not sources:
        raise ValueError("Add at least one background audio source.")
    if mode == "rebroadcast" and action == "emergency" and not emergency:
        raise ValueError("Add at least one emergency stream.")
    config = {"standby_mode": mode, "standby_sources": json.dumps(sources), "standby_msg_action": action,
        "standby_msg_priority": multicast_rtp_clean_msg_priority(request.form.get("standby_msg_priority")),
        "emergency_sources": json.dumps(emergency), "mute_priority_enabled": 1 if request.form.get("mute_priority_enabled") else 0,
        "mute_priority": multicast_rtp_clean_msg_priority(request.form.get("mute_priority"))}
    for key, default in MULTICAST_RTP_AMP_DEFAULTS.items():
        config[key] = multicast_rtp_clean_gain(request.form.get(key), default)
    config["amp_linein_broadcast"] = multicast_rtp_clean_gain(request.form.get("amp_linein_broadcast"), MULTICAST_RTP_LINEIN_AMP_DEFAULT)
    return config


def sound_card_form_html(row=None, error="", submit_label="Save"):
    row = dict(row or {})
    try:
        output_config = json.loads(row.get("config_json") or "{}")
        if not isinstance(output_config, dict):
            output_config = {}
    except Exception:
        output_config = {}
    current_token = str(row.get("device_token") or "")
    current_name = str(row.get("device_name") or "")
    added = {str(item.get("device_token") or "") for item in sound_card_rows()}
    devices = sound_card_outputs(probe=True)
    options = ['<option value="">Select an audio output</option>']
    current_found = False
    for device in devices:
        token = device["token"]
        selected = token == current_token or (not current_token and device["name"] == current_name)
        current_found = current_found or selected
        already_added = token in added and not selected
        suffix = " (already added)" if already_added else (" (Disconnected)" if not device["available"] else "")
        options.append(
            f'<option value="{h(token)}" data-name="{h(device["name"])}"'
            f'{" selected" if selected else ""}{" disabled" if already_added else ""}>'
            f'{h(device["name"] + suffix)}</option>'
        )
    if current_token and not current_found:
        options.append(
            f'<option value="{h(current_token)}" data-name="{h(current_name)}" selected>'
            f'{h((current_name or "Audio output") + " (Disconnected)")}</option>'
        )
    error_html = f'<div class="error">{h(error)}</div>' if error else ""
    standby_fields = sound_card_standby_fields_html(output_config)
    status_html = ""
    volume_html = ""
    if row.get("id"):
        current = sound_card_resolve_device(current_token, current_name, probe=True)
        status = "Connected" if current and current.get("available") else "Disconnected"
        status_html = f'<div class="row"><label>Status</label><span class="meta">{h(status)}</span></div>'
        system_volume, volume_control = sound_card_alsa_volume(current)
        requested_volume = row.get("volume")
        if requested_volume not in (None, ""):
            try:
                system_volume = max(0, min(100, int(requested_volume)))
            except (TypeError, ValueError):
                pass
        if system_volume is not None:
            volume_html = f'''<div class="row sound-volume-row"><label for="soundCardVolume">System output level</label><div class="sound-volume-control"><input type="range" id="soundCardVolume" name="volume" min="0" max="100" step="1" value="{system_volume}"><output id="soundCardVolumeValue" for="soundCardVolume">{system_volume}%</output></div></div>'''
        else:
            volume_html = '<div class="row"><label>System output level</label><span class="meta">No playback-volume control is exposed by this output.</span></div>'
    return f"""<style>
.sound-card-actions{{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-top:16px}}
.sound-card-actions .sound-action{{display:inline-flex;align-items:center;justify-content:center;box-sizing:border-box;border:0;border-radius:6px;padding:10px 18px;color:#fff!important;text-decoration:none;cursor:pointer;font:inherit;line-height:1.2}}
.sound-card-actions .sound-save{{background:#2e7d32}}
.sound-card-actions .sound-save:hover{{background:#256628}}
.sound-card-actions .sound-cancel{{background:#c62828}}
.sound-card-actions .sound-cancel:hover{{background:#a91f1f}}
.sound-card-actions .sound-refresh{{background:#1565c0}}
.sound-card-actions .sound-refresh:hover{{background:#0d51a0}}
.sound-volume-control{{display:flex;align-items:center;gap:12px;width:min(100%,520px)}}
.sound-volume-control input[type=range]{{flex:1;min-width:180px}}
.sound-volume-control output{{min-width:48px;font-weight:600;text-align:right}}
</style>{error_html}<form method="post" class="grid surface" id="soundCardForm">
<div class="row"><strong>Audio out (Line-out)</strong><span class="meta">Send broadcasts from Open Paging Server to a listening device such as speakers</span><label for="soundCardOutput">Select an audio output</label><select class="control" id="soundCardOutput" name="device_token" required>{''.join(options)}</select></div>
<input type="hidden" name="device_name" id="soundCardName" value="{h(current_name)}">
{status_html}
{volume_html}
{standby_fields}
<div class="sound-card-actions"><button class="sound-action sound-save" type="submit">{h(submit_label)}</button><a class="sound-action sound-cancel" target="_top" href="/admin/manage-endpoints">Cancel</a><a class="sound-action sound-refresh" href="">Refresh</a></div>
</form><script>
(function(){{var output=document.getElementById('soundCardOutput'), name=document.getElementById('soundCardName'), volume=document.getElementById('soundCardVolume'), volumeValue=document.getElementById('soundCardVolumeValue');
function sync(){{var option=output.options[output.selectedIndex]; name.value=option ? (option.getAttribute('data-name') || '') : '';}}
output.addEventListener('change', sync); sync();
if(volume && volumeValue){{volume.addEventListener('input',function(){{volumeValue.value=volume.value+'%';volumeValue.textContent=volume.value+'%';}});}}
}})();
</script>{sound_card_standby_script()}"""


SOUND_INPUT_DTMF_KEYS = "123456789*0#ABCD"


def sound_card_input_form_html(row=None, error="", theme="system", accent_color=None):
    from srv.web.branding import ACCENT_COLORS, accent_color_key

    accent, accent_hover, on_accent = ACCENT_COLORS[accent_color_key(accent_color)]
    row = dict(row or {})
    config = sound_card_input_config(row)
    devices = sound_card_inputs()
    token = str(row.get("device_token") or "")
    name = str(row.get("device_name") or "")
    options = ['<option value="">Select an audio input</option>']
    for device in devices:
        selected = device["token"] == token
        options.append(f'<option value="{h(device["token"])}" data-name="{h(device["name"])}" data-device="{h(device["device_id"])}"{" selected" if selected else ""}>{h(device["name"])}</option>')
    if token and not any(item["token"] == token for item in devices):
        options.append(f'<option value="{h(token)}" data-name="{h(name)}" selected>{h(name or "Audio input")} (Unavailable)</option>')
    groups = sip_fetch_groups()
    recipients = sound_input_group_dropdown(groups, "recipients", config.get("recipients") or [])
    days = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
    months = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")
    day_checks = sound_input_checks("schedule_days", zip(days, days), config.get("schedule_days", days))
    month_checks = sound_input_checks("schedule_months", enumerate(months, 1), config.get("schedule_months", range(1, 13)))
    mode = config.get("detection_type") or "sound_level"
    mode_options = "".join(f'<option value="{value}"{" selected" if mode == value else ""}>{label}</option>' for value, label in (
        ("sound_level", "Sound level"), ("inband_tones", "Inband tones"), ("contact_closure", "Contact closure"), ("jack_detection", "Jack detection")
    ))
    messages = sip_fetch_messages()
    confirmation_outputs = sound_input_confirmation_outputs()
    tones = sound_input_tone_rules_for_editor(config.get("tone_rules") or [])
    tone_html = "".join(
        sound_input_tone_rule(groups, index, tone, messages, confirmation_outputs) for index, tone in enumerate(tones)
    )
    tone_template = sound_input_tone_rule(groups, "new", {}, messages, confirmation_outputs)
    dtmf = json.dumps({key: sound_card_dtmf_frequencies(key) for key in SOUND_INPUT_DTMF_KEYS})
    gpio_device = str(config.get("gpio_device") or "")
    gpio_devices = []
    try:
        gpio_devices = sorted(str(path) for path in Path("/dev").glob("gpiochip*"))
    except Exception:
        pass
    gpio_line = h(config.get("gpio_line", ""))
    input_bias = str(config.get("input_bias") or "auto")
    contact_type = str(config.get("contact_type") or "normally_open")
    error_html = f'<div class="error">{h(error)}</div>' if error else ""
    return f'''<style>
#soundInputForm {{max-width:960px;gap:20px;color-scheme:light dark;accent-color:var(--ops-accent);background:light-dark(#fff,#232323);color:CanvasText}}
#soundInputForm[data-theme="light"] {{color-scheme:light}}
#soundInputForm[data-theme="dark"] {{color-scheme:dark}}
#soundInputForm [hidden] {{display:none}}
#soundInputForm fieldset {{min-inline-size:0;margin:0;padding:12px;border:1px solid color-mix(in srgb, currentColor 24%, transparent);border-radius:6px}}
#soundInputForm legend {{padding-inline:6px;font-weight:600}}
#soundInputForm h2 {{margin:0;font:inherit;font-size:1.2em;font-weight:600}}
#soundInputForm .meta {{margin:4px 0 0;color:light-dark(#5f6368,#bbb)}}
#soundInputForm .control,#soundInputForm .dropdown-panel {{background:Field;color:FieldText;border-color:light-dark(#ccd1d5,#555)}}
#soundInputForm .input-columns {{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%, 170px),1fr));gap:12px}}
#soundInputForm .input-choice {{display:flex;align-items:center;gap:12px;min-height:32px;color:inherit;overflow-wrap:anywhere}}
#soundInputForm input[type=radio] {{width:1.15em;height:1.15em;flex:none;margin:0;padding:0}}
#soundInputForm .md-checkmark {{box-sizing:border-box;background:Field;border-color:GrayText}}
#soundInputForm .md-checkbox-container:hover .md-checkmark {{border-color:var(--ops-accent)}}
#soundInputForm .md-checkbox-container input:checked ~ .md-checkmark {{background:var(--ops-accent);border-color:var(--ops-accent)}}
#soundInputForm .md-checkmark:after {{left:5px;top:1px;border-color:var(--ops-on-accent)}}
#soundInputForm .md-checkbox-container input:focus-visible ~ .md-checkmark {{outline:2px solid var(--ops-accent);outline-offset:2px}}
#soundInputForm .input-checks {{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%, 150px),1fr));gap:4px 12px;max-height:13rem;overflow:auto}}
#soundInputForm button[type=button] {{background:ButtonFace;color:ButtonText;border:1px solid color-mix(in srgb, ButtonText 30%, ButtonFace)}}
#soundInputForm button[type=button]:hover {{background:color-mix(in srgb, ButtonFace 88%, ButtonText)}}
#soundInputForm button[type=submit],#soundInputForm button#toneEditorSave {{background:var(--ops-accent);color:var(--ops-on-accent);border:1px solid transparent}}
#soundInputForm button[type=submit]:hover,#soundInputForm button#toneEditorSave:hover {{background:var(--ops-accent-hover)}}
#soundInputForm :focus-visible {{outline:2px solid var(--ops-accent);outline-offset:2px}}
#soundInputForm .input-actions {{display:flex;align-items:center;gap:16px;flex-wrap:wrap}}
#soundInputForm .input-actions a {{color:var(--ops-accent)}}
#soundInputForm .tone-steps {{display:flex;flex-wrap:wrap;gap:8px;padding:0;margin:0;list-style:none}}
#soundInputForm .tone-steps li {{display:flex}}
#soundInputForm .tone-steps button {{padding:6px 10px}}
#soundInputForm dialog {{width:min(520px,calc(100% - 36px));box-sizing:border-box;border:1px solid GrayText;border-radius:8px;background:Canvas;color:CanvasText}}
#soundInputForm dialog::backdrop {{background:#0008}}
</style>{error_html}
<form method="post" class="grid surface" id="soundInputForm" data-theme="{h(theme)}" style="--ops-accent:{accent};--ops-accent-hover:{accent_hover};--ops-on-accent:{on_accent}">
<header><h2>Audio in (Line-in)</h2><p class="meta">Trigger a broadcast or send a message from a connected audio input.</p></header>
{'<p class="meta">This input is disabled because its previous Send Message action used Sound level. Set up an inband tone rule to send messages, then enable the input.</p>' if mode == "sound_level" and config.get("sound_action") == "message" else ''}
{sound_input_check("enabled", "1", config.get("enabled", True), "Enable audio input")}
<div class="input-columns">
<label class="row">Audio input<select class="control" id="soundInput" name="device_token" required>{''.join(options)}</select></label>
<label class="row">Detection type<select class="control" id="detectionType" name="detection_type">{mode_options}</select></label>
</div>
<input type="hidden" id="soundInputName" name="device_name" value="{h(name)}">
<input type="hidden" id="soundInputDevice" name="device_id" value="{h(config.get('device_id') or '')}">
<fieldset id="inputRecipients"><legend>Recipient groups</legend>{recipients}</fieldset>
<fieldset id="soundLevelFields" class="grid"><legend>Sound level</legend>
<div class="input-columns">
<label class="row">Minimum threshold (dB)<input class="control" type="number" step="any" name="minimum_db" value="{h(config.get('minimum_db', 35))}" required></label>
<label class="row">Maximum threshold (dB)<input class="control" type="number" step="any" min="0" name="maximum_db" value="{h(config.get('maximum_db', ''))}"></label>
<label class="row">Activation delay (ms)<input class="control" type="number" min="0" name="activation_delay_ms" value="{h(config.get('activation_delay_ms', 150))}"></label>
<label class="row">Silence timeout (seconds)<input class="control" type="number" min="0" step="0.1" name="silence_timeout" value="{h(config.get('silence_timeout', 5))}"></label>
</div></fieldset>
<fieldset id="inbandFields" class="grid"><legend>Inband tone rules</legend>
<div id="toneRules" class="grid">{tone_html}</div>
<template id="toneRuleTemplate">{tone_template}</template>
<dialog id="toneEditor" aria-labelledby="toneEditorTitle">
<div class="grid">
<h2 id="toneEditorTitle">Tone</h2>
<select class="control" id="toneEditorTemplate" aria-label="Choose a template">{dtmf_template_options()}</select>
<div class="input-columns">
{''.join(f'<label class="row">Frequency {index} (Hz)<input class="control tone-frequency" type="number" min="300" max="1800" step="any" disabled></label>' for index in range(1, 5))}
</div>
<div class="input-actions"><button type="button" id="toneEditorSave">Save tone</button><button type="button" id="toneEditorCancel">Cancel</button></div>
</div>
</dialog>
<button type="button" id="toneAdd">Add tone rule</button></fieldset>
<fieldset id="contactSettings"><legend>Contact closure</legend>
<div class="input-columns">
<label class="row">GPIO device<select class="control" name="gpio_device">
<option value="">Select a GPIO device</option>
{"".join(f'<option value="{h(device)}"{" selected" if gpio_device == device else ""}>{h(device)}</option>' for device in gpio_devices)}
{"" if not gpio_device or gpio_device in gpio_devices else f'<option value="{h(gpio_device)}" selected>{h(gpio_device)}</option>'}
</select></label>
<label class="row">GPIO line<input class="control" type="number" min="0" name="gpio_line" value="{gpio_line}" required></label>
<label class="row">Input bias<select class="control" name="input_bias">
{"".join(f'<option value="{value}"{" selected" if input_bias == value else ""}>{label}</option>' for value, label in (
    ("auto", "Auto"), ("pull_up", "Pull-up"), ("pull_down", "Pull-down"), ("disabled", "Disabled")
))}
</select></label>
</div>
<fieldset><legend>Contact type</legend>
<div class="input-columns">
<label class="input-choice"><input type="radio" name="contact_type" value="normally_open"{" checked" if contact_type == "normally_open" else ""}> Normally open</label>
<label class="input-choice"><input type="radio" name="contact_type" value="normally_closed"{" checked" if contact_type == "normally_closed" else ""}> Normally closed</label>
</div></fieldset>
</fieldset>
<fieldset class="grid"><legend>Broadcast</legend>
<div class="input-columns">
<label class="row">Broadcast name<input class="control" name="broadcast_name" maxlength="100" value="{h(config.get('broadcast_name') or '')}"></label>
<label class="row">Maximum duration (seconds)<input class="control" type="number" min="0" name="maximum_duration" value="{h(config.get('maximum_duration', 0))}"></label>
</div>
{sound_input_check("skip_page_tones", "1", config.get("skip_page_tones", True), "Skip pre-page and post-page tones")}
</fieldset>
<fieldset class="grid"><legend>Schedule</legend>
{sound_input_check("schedule_enabled", "1", config.get("schedule_enabled"), "Limit input to scheduled times", control_id="scheduleEnabled")}
<div id="scheduleFields" class="grid">
<div class="input-columns">
<label class="row">Start time<input class="control" type="time" name="schedule_start" value="{h(config.get('schedule_start') or '00:00')}"></label>
<label class="row">End time<input class="control" type="time" name="schedule_end" value="{h(config.get('schedule_end') or '23:59')}"></label>
</div>
<fieldset><legend>Active days</legend><div class="input-checks">{day_checks}</div></fieldset>
<fieldset><legend>Active months</legend><div class="input-checks">{month_checks}</div></fieldset>
</div></fieldset>
<div class="input-actions"><button type="submit">Save</button><a target="_top" href="/admin/manage-endpoints">Cancel</a></div>
</form>
<script>
(() => {{
    const mode = document.getElementById('detectionType');
    const sections = {{
        soundLevelFields: mode => mode === 'sound_level',
        inbandFields: mode => mode === 'inband_tones',
        contactSettings: mode => mode === 'contact_closure',
        inputRecipients: mode => mode !== 'inband_tones'
    }};
    function updateMode() {{
        for (const [id, visible] of Object.entries(sections)) {{
            const section = document.getElementById(id);
            section.disabled = section.hidden = !visible(mode.value);
        }}
    }}
    mode.addEventListener('change', updateMode);
    updateMode();

    function updateGroups(picker) {{
        const count = picker.querySelectorAll('input:checked').length;
        picker.querySelector('summary').textContent = count ? count + (count === 1 ? ' group selected' : ' groups selected') : 'Select recipient groups';
    }}
    const form = document.getElementById('soundInputForm');
    form.querySelectorAll('.input-group-picker').forEach(updateGroups);
    form.addEventListener('change', event => {{
        const picker = event.target.closest('.input-group-picker');
        if (picker) updateGroups(picker);
    }});
    document.addEventListener('click', event => {{
        form.querySelectorAll('.input-group-picker[open]').forEach(picker => {{
            if (!picker.contains(event.target)) picker.open = false;
        }});
    }});
    form.addEventListener('keydown', event => {{
        const picker = event.target.closest('.input-group-picker[open]');
        if (event.key === 'Escape' && picker) {{
            event.preventDefault();
            picker.open = false;
            picker.querySelector('summary').focus();
        }}
    }});

    const input = document.getElementById('soundInput');
    const name = document.getElementById('soundInputName');
    const device = document.getElementById('soundInputDevice');
    input.addEventListener('change', () => {{
        const option = input.selectedOptions[0];
        name.value = option?.dataset.name || '';
        device.value = option?.dataset.device || '';
    }});
    if (input.selectedOptions[0]?.dataset.device) {{
        device.value = input.selectedOptions[0].dataset.device;
    }}
    if (input.selectedOptions[0]?.dataset.name) {{
        name.value = input.selectedOptions[0].dataset.name;
    }}

    const schedule = document.getElementById('scheduleEnabled');
    const scheduleFields = document.getElementById('scheduleFields');
    function updateSchedule() {{ scheduleFields.hidden = !schedule.checked; }}
    schedule.addEventListener('change', updateSchedule);
    updateSchedule();

    const rules = document.getElementById('toneRules');
    const template = document.getElementById('toneRuleTemplate');
    const dtmf = {dtmf};
    const editor = document.getElementById('toneEditor');
    const toneTemplate = document.getElementById('toneEditorTemplate');
    const frequencies = [...editor.querySelectorAll('.tone-frequency')];
    let editedSequence, editedIndex, editorOpener, selectedTemplate;

    function renderSequence(fieldset, sequence) {{
        fieldset.querySelector('.tone-sequence-value').value = JSON.stringify(sequence);
        const list = fieldset.querySelector('.tone-steps');
        list.replaceChildren();
        sequence.forEach((tone, index) => {{
            const item = document.createElement('li');
            const edit = document.createElement('button');
            edit.type = 'button';
            edit.dataset.editTone = index;
            edit.textContent = tone.template ? 'DTMF ' + tone.template : tone.frequencies.join(' + ') + ' Hz';
            const remove = document.createElement('button');
            remove.type = 'button';
            remove.dataset.removeTone = index;
            remove.textContent = '×';
            remove.setAttribute('aria-label', 'Remove tone ' + (index + 1));
            item.append(edit, remove);
            list.append(item);
        }});
    }}
    function readSequence(fieldset) {{
        return JSON.parse(fieldset.querySelector('.tone-sequence-value').value);
    }}
    rules.querySelectorAll('.tone-sequence').forEach(fieldset => renderSequence(fieldset, readSequence(fieldset)));

    function setFrequencies(values) {{
        frequencies.forEach((field, index) => {{
            field.value = values[index] ?? '';
            field.disabled = false;
        }});
    }}
    toneTemplate.addEventListener('change', () => {{
        selectedTemplate = toneTemplate.value;
        setFrequencies(dtmf[selectedTemplate] || []);
        toneTemplate.value = '';
    }});
    frequencies.forEach(field => field.addEventListener('input', () => {{ selectedTemplate = ''; }}));
    document.getElementById('toneEditorCancel').addEventListener('click', () => editor.close());
    editor.addEventListener('close', () => {{
        frequencies.forEach(field => {{ field.disabled = true; }});
        (editorOpener.isConnected ? editorOpener : editedSequence.querySelector('.tone-step-add')).focus();
    }});
    editor.addEventListener('keydown', event => {{
        if (event.key === 'Enter' && event.target.matches('input')) {{
            event.preventDefault();
            document.getElementById('toneEditorSave').click();
        }}
    }});
    document.getElementById('toneEditorSave').addEventListener('click', () => {{
        frequencies[0].required = !frequencies.some(field => field.value);
        if (!frequencies.every(field => field.reportValidity())) return;
        const sequence = readSequence(editedSequence);
        sequence[editedIndex] = {{
            template: selectedTemplate,
            frequencies: frequencies.map(field => field.value).filter(Boolean)
        }};
        renderSequence(editedSequence, sequence);
        editor.close();
    }});
    let nextRule = {len(tones)};
    function updateToneAction(rule) {{
        const action = rule.querySelector('[name="tone_direction"]').value;
        const messageFields = rule.querySelector('.tone-message-fields');
        const confirmationFields = rule.querySelector('.tone-confirmation-fields');
        const endSequence = rule.querySelector('.tone-end-sequence');
        const endFields = rule.querySelector('.tone-end-fields');
        const endWithTone = rule.querySelector('.tone-end-detection').value === 'tone';
        const silenceFields = rule.querySelector('.tone-end-silence');
        rule.querySelector('.tone-first-sequence legend').textContent = action === 'paging' ? 'Start tone sequence' : 'Tone sequence';
        endFields.hidden = endFields.disabled = action !== 'paging';
        endSequence.hidden = endSequence.disabled = !endWithTone;
        silenceFields.hidden = endWithTone;
        silenceFields.querySelector('input').disabled = endWithTone;
        messageFields.hidden = messageFields.disabled = action !== 'message';
        confirmationFields.hidden = !rule.querySelector('.tone-confirmation-toggle').checked;
        confirmationFields.querySelector('select').disabled = confirmationFields.hidden;
    }}
    rules.querySelectorAll('.tone-rule').forEach(updateToneAction);
    rules.addEventListener('change', event => {{
        if (event.target.matches('[name="tone_direction"], .tone-confirmation-toggle, .tone-end-detection')) {{
            updateToneAction(event.target.closest('.tone-rule'));
        }}
    }});
    document.getElementById('toneAdd').addEventListener('click', () => {{
        const rule = template.content.cloneNode(true);
        rule.querySelector('[name="tone_rule"]').value = nextRule;
        for (const field of rule.querySelectorAll('[name$="_new"]')) {{
            field.name = field.name.replace(/new$/, nextRule);
        }}
        updateToneAction(rule.querySelector('.tone-rule'));
        nextRule++;
        rules.append(rule);
        rules.lastElementChild.querySelector('select').focus();
    }});
    rules.addEventListener('click', event => {{
        const rule = event.target.closest('.tone-rule');
        if (!rule) return;
        if (event.target.matches('.tone-remove')) {{
            rule.remove();
            document.getElementById('toneAdd').focus();
        }} else if (event.target.matches('[data-remove-tone]')) {{
            const fieldset = event.target.closest('.tone-sequence');
            const sequence = readSequence(fieldset);
            sequence.splice(Number(event.target.dataset.removeTone), 1);
            renderSequence(fieldset, sequence);
            fieldset.querySelector('.tone-step-add').focus();
        }} else if (event.target.matches('.tone-step-add, [data-edit-tone]')) {{
            editedSequence = event.target.closest('.tone-sequence');
            const sequence = readSequence(editedSequence);
            editorOpener = event.target;
            editedIndex = Number(event.target.dataset.editTone ?? sequence.length);
            const tone = sequence[editedIndex];
            selectedTemplate = tone?.template || '';
            setFrequencies(dtmf[selectedTemplate] || tone?.frequencies || []);
            editor.showModal();
        }}
    }});
}})();
</script>'''


def sound_input_check(name, value, checked, label, *, control_id="", css_class=""):
    input_id = f' id="{h(control_id)}"' if control_id else ""
    input_class = f' class="{h(css_class)}"' if css_class else ""
    return (
        f'<label class="input-choice md-checkbox-container"><input type="checkbox" name="{h(name)}" value="{h(value)}"'
        f'{input_id}{input_class}{" checked" if checked else ""}>'
        f'<span class="md-checkmark" aria-hidden="true"></span><span class="md-checkbox-text">{h(label)}</span></label>'
    )


def sound_input_checks(name, options, selected):
    selected = {str(value) for value in selected}
    return "".join(sound_input_check(name, value, str(value) in selected, label) for value, label in options)


def sound_input_group_dropdown(groups, name, selected):
    if not groups:
        return "<p>No groups configured.</p>"
    options = sorted(
        ((group["id"], str(group.get("name") or "Unnamed group")) for group in groups),
        key=lambda option: option[1].casefold(),
    )
    return (
        '<details class="input-group-picker dropdown-checklist"><summary class="control">Select recipient groups</summary>'
        f'<div class="dropdown-panel">{sound_input_checks(name, options, selected)}</div></details>'
    )


def sound_input_tone_recipients(rule):
    if "recipients" in rule:
        return rule["recipients"]
    recipient = rule.get("recipient")
    return [str(recipient)] if recipient not in (None, "") else []


def sound_input_tone_sequence(rule):
    if "sequence" in rule:
        return rule["sequence"]
    template = rule.get("template") or ""
    frequencies = rule.get("frequencies") or []
    return [{"template": template, "frequencies": frequencies}] if template or frequencies else []


def sound_input_tone_rules_for_editor(rules):
    legacy = {}
    for index, rule in enumerate(rules):
        direction = rule.get("direction") or "start"
        if direction in {"start", "end"}:
            groups = frozenset(map(str, sound_input_tone_recipients(rule)))
            legacy.setdefault(groups, {"start": [], "end": []})[direction].append(index)
    pairs = {
        match["start"][0]: match["end"][0] for match in legacy.values()
        if len(match["start"]) == len(match["end"]) == 1
    }
    paired_ends = set(pairs.values())
    result = []
    for index, rule in enumerate(rules):
        if index in paired_ends:
            continue
        direction = rule.get("direction") or "start"
        if direction not in {"start", "end"}:
            result.append(rule)
            continue
        start = rule if direction == "start" else {}
        end = rules[pairs[index]] if index in pairs else rule if direction == "end" else {}
        result.append({
            **start,
            "direction": "paging",
            "recipients": sound_input_tone_recipients(rule),
            "sequence": sound_input_tone_sequence(start),
            "end_sequence": sound_input_tone_sequence(end),
            "end_min_ms": end.get("min_ms", 100),
            "end_max_ms": end.get("max_ms", ""),
        })
    return result


def sound_input_tone_rule(groups, index, tone, messages, confirmation_outputs):
    sequence = h(json.dumps(sound_input_tone_sequence(tone)))
    end_sequence = h(json.dumps(tone.get("end_sequence") or []))
    recipients = sound_input_group_dropdown(groups, f"tone_recipients_{index}", sound_input_tone_recipients(tone))
    direction = tone.get("direction") or "paging"
    end_with_silence = tone.get("end_detection") == "silence"
    message_id = str(tone.get("message_id") or "")
    message_options = "".join(
        f'<option value="{h(message["id"])}"{" selected" if str(message["id"]) == message_id else ""}>{h(message.get("name") or message["id"])}</option>'
        for message in messages
    )
    confirmation_target = tone.get("confirmation_target") or ""
    confirmation_options = "".join(
        f'<option value="{h(target)}"{" selected" if target == confirmation_target else ""}>{h(label)}</option>'
        for target, label in confirmation_outputs
    )
    return f'''<fieldset class="tone-rule grid"><legend>Tone rule</legend>
<input type="hidden" name="tone_rule" value="{index}">
<div class="input-columns">
<label class="row">Action<select class="control" name="tone_direction">
<option value="paging">Paging</option>
<option value="message"{" selected" if direction == "message" else ""}>Send Message</option>
</select></label>
</div>
<fieldset class="tone-message-fields grid"{" hidden disabled" if direction != "message" else ""}><legend>Message</legend>
<label class="row">Saved message<select class="control" name="tone_message_id_{index}" required><option value="">{'Select a message' if message_options else 'No messages configured'}</option>{message_options}</select></label>
{sound_input_check(f"tone_play_confirmation_{index}", "1", tone.get("play_confirmation_tone"), "Play confirmation tone", css_class="tone-confirmation-toggle")}
<label class="row tone-confirmation-fields"{" hidden" if not tone.get("play_confirmation_tone") else ""}>Confirmation endpoint<select class="control" name="tone_confirmation_target_{index}" required{" disabled" if not tone.get("play_confirmation_tone") else ""}><option value="">{'Select an output endpoint' if confirmation_options else 'No output endpoints configured'}</option>{confirmation_options}</select></label>
</fieldset>
<fieldset><legend>Recipient groups</legend>{recipients}</fieldset>
<fieldset class="grid tone-sequence tone-first-sequence"><legend>{'Start tone sequence' if direction == 'paging' else 'Tone sequence'}</legend>
<input type="hidden" class="tone-sequence-value" name="tone_sequence" value="{sequence}">
<ol class="tone-steps"></ol>
<button type="button" class="tone-step-add">+ Add tone</button>
<div class="input-columns">
<label class="row">Minimum tone duration (ms)<input class="control" name="tone_min_ms" type="number" min="0" step="any" value="{h(tone.get("min_ms", 100))}"></label>
<label class="row">Maximum tone duration (ms)<input class="control" name="tone_max_ms" type="number" min="0" step="any" value="{h(tone.get("max_ms", ""))}"></label>
</div>
</fieldset>
<fieldset class="grid tone-end-fields"{" hidden disabled" if direction != "paging" else ""}><legend>End</legend>
<label class="row">Detection type<select class="control tone-end-detection" name="tone_end_detection_{index}">
<option value="tone">Tone detection</option><option value="silence"{" selected" if end_with_silence else ""}>Silence detection</option>
</select></label>
<fieldset class="grid tone-sequence tone-end-sequence"{" hidden disabled" if end_with_silence else ""}><legend>End tone sequence</legend>
<input type="hidden" class="tone-sequence-value" name="tone_end_sequence_{index}" value="{end_sequence}">
<ol class="tone-steps"></ol>
<button type="button" class="tone-step-add">+ Add tone</button>
<div class="input-columns">
<label class="row">Minimum tone duration (ms)<input class="control" name="tone_end_min_ms_{index}" type="number" min="0" step="any" value="{h(tone.get("end_min_ms", 100))}"></label>
<label class="row">Maximum tone duration (ms)<input class="control" name="tone_end_max_ms_{index}" type="number" min="0" step="any" value="{h(tone.get("end_max_ms", ""))}"></label>
</div>
</fieldset>
<label class="row tone-end-silence"{" hidden" if not end_with_silence else ""}>Silence duration (seconds)<input class="control" name="tone_end_silence_{index}" type="number" min="0" step="any" value="{h(tone.get("end_silence_seconds", 15))}" required{" disabled" if not end_with_silence else ""}></label>
</fieldset>
<button type="button" class="tone-remove">Remove rule</button>
</fieldset>'''


def dtmf_template_options():
    return '<option value="" disabled selected>Choose a template</option>' + "".join(
        f'<option value="{key}">DTMF {key}</option>' for key in SOUND_INPUT_DTMF_KEYS
    )


def sound_input_confirmation_outputs():
    outputs = [
        (f"{SOUND_CARD_MODULE}/output-{row['id']}", "Sound card", row["device_name"])
        for row in sound_card_rows() if str(row.get("direction") or "output").lower() == "output"
    ]
    outputs.extend(
        (f"{MULTICAST_RTP_MODULE}/stream-{row['id']}", "Multicast RTP", row["name"])
        for row in multicast_rtp_rows() if str(row.get("direction") or "output").lower() == "output"
    )
    return [
        (target, f"{endpoint_type} — {name}")
        for target, endpoint_type, name in sorted(outputs, key=lambda endpoint: str(endpoint[2]).casefold())
    ]


def play_sound_input_confirmation(target, stop_event):
    module_name, _, endpoint = target.partition("/")
    expected_prefix = {SOUND_CARD_MODULE: "output-", MULTICAST_RTP_MODULE: "stream-"}.get(module_name)
    if not expected_prefix or not endpoint.startswith(expected_prefix) or not endpoint[len(expected_prefix):].isdigit():
        raise ValueError("Invalid confirmation endpoint.")
    with loaded_modules_lock:
        module = loaded_modules.get(module_name)
    if module is None:
        raise RuntimeError("Confirmation endpoint module is unavailable.")
    stream_id = uuid.uuid4().hex
    state = create_stream_state(stream_id, {module_name: [endpoint]})
    try:
        metadata = {"internal_streaming_codec": INTERNAL_STREAMING_CODEC_PCM}
        if module_name == SOUND_CARD_MODULE:
            module.handle_dispatch("prepare_audio", stream_id, None, [endpoint], metadata, exact_targets=True)
        else:
            module.handle_dispatch("prepare_audio", stream_id, None, [endpoint], metadata)
        if not state.ready_event.wait(5) or module_name not in state.ready_modules:
            raise RuntimeError("Confirmation endpoint did not become ready.")
        samples = [
            round(8192 * math.sin(math.tau * 1000 * index / ENDPOINT_PCM_SAMPLE_RATE))
            for index in range(ENDPOINT_PCM_SAMPLES_PER_CHANNEL)
        ]
        frame = b"".join(struct.pack("<h", sample) * ENDPOINT_PCM_CHANNELS for sample in samples)
        frame_duration = ENDPOINT_PCM_SAMPLES_PER_CHANNEL / ENDPOINT_PCM_SAMPLE_RATE
        started_at = time.monotonic()
        for index in range(round(3 / frame_duration)):
            if stop_event.is_set():
                return
            module.receive_audio(frame, stream_id)
            if stop_event.wait(max(0, started_at + (index + 1) * frame_duration - time.monotonic())):
                return
        stop_event.wait(0.1)
    finally:
        try:
            module.end_stream(stream_id)
        finally:
            pop_stream_state(stream_id)


def parse_sound_input_tone_sequence(raw):
    try:
        sequence = json.loads(raw)
        if not isinstance(sequence, list):
            raise ValueError
        tones = []
        for step in sequence:
            template = step["template"]
            frequencies = step["frequencies"]
            if not isinstance(template, str) or not isinstance(frequencies, list) or len(frequencies) > 4:
                raise ValueError
            if template:
                frequencies = sound_card_dtmf_frequencies(template)
                if not frequencies or template != template.upper():
                    raise ValueError
            else:
                frequencies = [float(value) for value in frequencies]
                if not frequencies or len(set(frequencies)) != len(frequencies) or not all(300 <= value <= 1800 for value in frequencies):
                    raise ValueError
            tones.append({"template": template, "frequencies": list(frequencies)})
        return tones
    except (TypeError, ValueError, KeyError, OverflowError):
        raise ValueError("Choose a DTMF template or enter frequencies between 300 and 1800 Hz for each tone.")


def sound_input_tone_rule_signature(rule):
    def sequence_signature(sequence):
        try:
            return parse_sound_input_tone_sequence(json.dumps(sequence))
        except ValueError:
            return sequence

    def duration_signature(value):
        if value in (None, ""):
            return ""
        try:
            number = float(value)
        except (TypeError, ValueError):
            return str(value)
        return number if math.isfinite(number) else str(value)

    direction = rule.get("direction") or "paging"
    signature = {
        "direction": direction,
        "recipients": frozenset(map(str, sound_input_tone_recipients(rule))),
        "sequence": sequence_signature(sound_input_tone_sequence(rule)),
        "min_ms": duration_signature(rule.get("min_ms", 100)),
        "max_ms": duration_signature(rule.get("max_ms", "")),
    }
    if direction == "paging":
        end_detection = rule.get("end_detection") or "tone"
        signature["end_detection"] = end_detection
        if end_detection == "silence":
            signature["end_silence_seconds"] = duration_signature(rule.get("end_silence_seconds", 15))
        else:
            signature.update(
                end_sequence=sequence_signature(rule.get("end_sequence") or []),
                end_min_ms=duration_signature(rule.get("end_min_ms", 100)),
                end_max_ms=duration_signature(rule.get("end_max_ms", "")),
            )
    elif direction == "message":
        signature.update(
            message_id=str(rule.get("message_id") or ""),
            play_confirmation_tone=bool(rule.get("play_confirmation_tone")),
            confirmation_target=rule.get("confirmation_target") or "",
        )
    return signature


def sound_card_input_config_from_request(request, *, validate=True, existing_tone_rules=()):
    form = request.form
    mode = str(form.get("detection_type") or "sound_level")
    minimum = form.get("minimum_db", "35")
    if validate:
        if mode not in {"sound_level", "inband_tones", "contact_closure", "jack_detection"}:
            raise ValueError("Choose a valid detection type.")
        if mode == "sound_level":
            try:
                minimum = float(minimum)
            except (TypeError, ValueError):
                raise ValueError("Minimum threshold is required.")
        for field, label in (("maximum_db", "Maximum threshold"), ("activation_delay_ms", "Activation delay"), ("silence_timeout", "Silence timeout"), ("maximum_duration", "Maximum duration")):
            value = form.get(field, "")
            if value not in (None, ""):
                try:
                    if float(value) < 0:
                        raise ValueError
                except (TypeError, ValueError):
                    raise ValueError(f"{label} must be a non-negative number.")
        if mode != "inband_tones" and not form.getlist("recipients"):
            raise ValueError("Select at least one recipient group.")
        if mode == "contact_closure":
            try:
                int(form.get("gpio_line"))
            except (TypeError, ValueError):
                raise ValueError("Enter a GPIO line number.")

    preserve_legacy_rules = any((rule.get("direction") or "start") in {"start", "end"} for rule in existing_tone_rules)
    if preserve_legacy_rules and mode == "inband_tones":
        submitted = sound_card_input_config_from_request(request, validate=False)["tone_rules"]
        existing = sound_input_tone_rules_for_editor(existing_tone_rules)
        preserve_legacy_rules = (
            [sound_input_tone_rule_signature(rule) for rule in submitted]
            == [sound_input_tone_rule_signature(rule) for rule in existing]
        )

    tones = []
    if preserve_legacy_rules:
        tones = existing_tone_rules
    elif mode == "inband_tones":
        rule_ids = form.getlist("tone_rule")
        directions = form.getlist("tone_direction")
        sequences = form.getlist("tone_sequence")
        minimums = form.getlist("tone_min_ms")
        maximums = form.getlist("tone_max_ms")
        if validate and (
            len(set(rule_ids)) != len(rule_ids)
            or any(len(values) != len(rule_ids) for values in (directions, sequences, minimums, maximums))
        ):
            raise ValueError("Invalid inband tone rule fields.")
        message_ids = confirmation_targets = None
        for rule_id, direction, raw_sequence, min_ms, max_ms in zip(rule_ids, directions, sequences, minimums, maximums):
            recipients = form.getlist(f"tone_recipients_{rule_id}")
            end_detection = form.get(f"tone_end_detection_{rule_id}") or "tone"
            end_with_tone = direction == "paging" and end_detection == "tone"
            try:
                sequence = parse_sound_input_tone_sequence(raw_sequence)
            except ValueError:
                if validate:
                    raise
                sequence = []
            end_min_ms = form.get(f"tone_end_min_ms_{rule_id}", "100")
            end_max_ms = form.get(f"tone_end_max_ms_{rule_id}", "")
            end_sequence = []
            if end_with_tone:
                try:
                    end_sequence = parse_sound_input_tone_sequence(form.get(f"tone_end_sequence_{rule_id}") or "[]")
                except ValueError:
                    if validate:
                        raise
            if validate:
                durations = (min_ms, max_ms, end_min_ms, end_max_ms) if end_with_tone else (min_ms, max_ms)
                try:
                    if any(value and (not math.isfinite(float(value)) or float(value) < 0) for value in durations):
                        raise ValueError
                except (TypeError, ValueError):
                    raise ValueError("Tone durations must be non-negative numbers.")
                if direction not in {"paging", "message"}:
                    raise ValueError("Choose a valid inband tone rule action.")
                if direction == "paging" and not sequence:
                    raise ValueError("Add a start tone sequence for each Paging rule.")
                if end_with_tone and not end_sequence:
                    raise ValueError("Add an end tone sequence for each Paging rule that ends with tone detection.")
                if not sequence:
                    continue
                if not recipients:
                    raise ValueError("Select at least one recipient group for each tone rule.")
            rule = {
                "recipients": recipients,
                "direction": direction,
                "sequence": sequence,
                "min_ms": min_ms,
                "max_ms": max_ms,
            }
            if direction == "message":
                message_id = str(form.get(f"tone_message_id_{rule_id}") or "")
                play_confirmation = form.get(f"tone_play_confirmation_{rule_id}") == "1"
                target = str(form.get(f"tone_confirmation_target_{rule_id}") or "") if play_confirmation else ""
                if validate:
                    if message_ids is None:
                        message_ids = {str(message["id"]) for message in sip_fetch_messages()}
                    if message_id not in message_ids:
                        raise ValueError("Select an available message for each Send Message rule.")
                    if play_confirmation:
                        if confirmation_targets is None:
                            confirmation_targets = dict(sound_input_confirmation_outputs())
                        if target not in confirmation_targets:
                            raise ValueError("Select an available confirmation endpoint.")
                rule.update(message_id=message_id, play_confirmation_tone=play_confirmation, confirmation_target=target)
            elif direction == "paging":
                rule["end_detection"] = end_detection
                if end_with_tone:
                    rule.update(end_sequence=end_sequence, end_min_ms=end_min_ms, end_max_ms=end_max_ms)
                elif end_detection == "silence":
                    seconds = form.get(f"tone_end_silence_{rule_id}", "15")
                    if validate:
                        try:
                            seconds = float(seconds)
                            if not math.isfinite(seconds) or seconds < 0:
                                raise ValueError
                        except (TypeError, ValueError):
                            raise ValueError("Enter a non-negative silence duration in seconds.")
                    rule["end_silence_seconds"] = seconds
                elif validate:
                    raise ValueError("Choose a valid Paging end detection type.")
            tones.append(rule)
        if validate and not tones:
            raise ValueError("Add at least one inband tone rule.")
    config = {
        "enabled": request.form.get("enabled") == "1",
        "device_id": str(request.form.get("device_id") or ""),
        "detection_type": mode,
        "recipients": request.form.getlist("recipients"),
        "minimum_db": minimum,
        "maximum_db": request.form.get("maximum_db") or "",
        "activation_delay_ms": request.form.get("activation_delay_ms") or 150,
        "silence_timeout": request.form.get("silence_timeout") or 5,
        "tone_rules": tones,
        "gpio_device": str(request.form.get("gpio_device") or ""),
        "gpio_line": request.form.get("gpio_line") or "",
        "input_bias": request.form.get("input_bias") or "auto",
        "contact_type": request.form.get("contact_type") or "normally_open",
        "maximum_duration": request.form.get("maximum_duration") or 0,
        "skip_page_tones": request.form.get("skip_page_tones") == "1",
        "broadcast_name": str(request.form.get("broadcast_name") or "").strip()[:100],
        "schedule_enabled": request.form.get("schedule_enabled") == "1",
        "schedule_days": request.form.getlist("schedule_days"),
        "schedule_months": request.form.getlist("schedule_months"),
        "schedule_start": request.form.get("schedule_start") or "00:00",
        "schedule_end": request.form.get("schedule_end") or "23:59",
    }
    return config


def sound_card_input_config(row):
    try:
        config = json.loads(row.get("config_json") or "{}")
    except Exception:
        return {}
    if not isinstance(config, dict):
        return {}
    if (config.get("detection_type") or "sound_level") == "sound_level" and config.get("sound_action") == "message":
        config["enabled"] = False
    return config


def sound_card_dtmf_frequencies(key):
    rows = {
        "1": (697, 1209), "2": (697, 1336), "3": (697, 1477), "A": (697, 1633),
        "4": (770, 1209), "5": (770, 1336), "6": (770, 1477), "B": (770, 1633),
        "7": (852, 1209), "8": (852, 1336), "9": (852, 1477), "C": (852, 1633),
        "*": (941, 1209), "0": (941, 1336), "#": (941, 1477), "D": (941, 1633),
    }
    return rows.get(str(key or "").upper(), ())


def sound_card_tone_power(samples, frequency):
    coefficient = 2 * math.cos(2 * math.pi * float(frequency) / 8000)
    q1 = 0.0
    q2 = 0.0
    for value in samples:
        q0 = coefficient * q1 - q2 + value
        q2, q1 = q1, q0
    return max(0.0, q1 * q1 + q2 * q2 - coefficient * q1 * q2) / max(1, len(samples) * len(samples))


def sound_card_tone_band_power(samples, frequency):
    offset = float(frequency) * 0.015
    return max(sound_card_tone_power(samples, frequency - offset), sound_card_tone_power(samples, frequency), sound_card_tone_power(samples, frequency + offset))


def sound_card_tone_detect(samples, frequencies):
    if not samples or not frequencies:
        return False
    sample_mean = sum(samples) / len(samples)
    centered = [value - sample_mean for value in samples]
    energy = sum(value * value for value in centered) / len(centered)
    if energy < 400:
        return False
    targets = []
    for frequency in frequencies[:4]:
        try:
            target = float(frequency)
        except (TypeError, ValueError):
            continue
        if 300 <= target <= 1800 and target not in targets:
            targets.append(target)
    if len(targets) != len(frequencies[:4]):
        return False
    powers = {target: sound_card_tone_band_power(centered, target) for target in targets}
    if any(power < energy * 0.09 for power in powers.values()):
        return False
    if len(targets) == 2:
        low_targets = (697, 770, 852, 941)
        high_targets = (1209, 1336, 1477, 1633)
        low = next((target for target in targets if target in low_targets), None)
        high = next((target for target in targets if target in high_targets), None)
        if low is not None and high is not None:
            low_powers = {target: sound_card_tone_band_power(centered, target) for target in low_targets}
            high_powers = {target: sound_card_tone_band_power(centered, target) for target in high_targets}
            if low_powers[low] < max(low_powers.values()) / 1.4:
                return False
            if high_powers[high] < max(high_powers.values()) / 1.4:
                return False
            low_energy = powers[low]
            high_energy = powers[high]
            if min(low_energy, high_energy) < max(low_energy, high_energy) * 0.1:
                return False
    return True


class SoundInputToneSequence:
    def __init__(self, rule):
        self.steps = tuple(
            sound_card_dtmf_frequencies(step.get("template")) if step.get("template")
            else tuple(sorted(float(value) for value in step.get("frequencies") or [] if value))
            for step in sound_input_tone_sequence(rule)
        )
        self.minimum = float(rule.get("min_ms") or 0) / 1000
        maximum = rule.get("max_ms")
        self.maximum = None if maximum in (None, "") else float(maximum) / 1000
        self.reset()

    def reset(self):
        self.position = 0
        self.candidate = None
        self.hits = 0
        self.consumed = False
        self.started_at = 0
        self.last_detected_at = 0
        self.last_step_at = 0

    def detect(self, tone, now):
        if self.position and now - self.last_step_at > 2:
            self.position = 0
        released = now - self.last_detected_at >= 0.06
        if tone is None:
            if released:
                self.candidate = None
            return False
        if tone != self.candidate or released:
            self.candidate = tone
            self.hits = 0
            self.consumed = False
            self.started_at = now
        self.last_detected_at = now
        if self.consumed:
            if self.position and tone == self.steps[self.position - 1]:
                self.last_step_at = now
            return False
        self.hits += 1
        elapsed = now - self.started_at
        if self.hits < 3 or elapsed < self.minimum or (self.maximum is not None and elapsed > self.maximum):
            return False
        self.consumed = True
        self.last_step_at = now
        if tone == self.steps[self.position]:
            self.position += 1
            if self.position == len(self.steps):
                self.position = 0
                return True
        else:
            self.position = int(tone == self.steps[0])
        return False


def sound_card_pcm48_stereo_to_mono8(frame):
    samples = struct.unpack("<1920h", bytes(frame[:ENDPOINT_PCM_FRAME_BYTES]))
    mono = []
    for offset in range(0, len(samples), 12):
        mono.append(int(round(sum(samples[offset:offset + 12]) / 12)))
    return mono


def sound_card_publish_input_frame(endpoint_id, frame):
    endpoint_id = str(endpoint_id or "").strip()
    if not endpoint_id:
        return
    with sound_card_input_frame_lock:
        state = sound_card_input_frames.setdefault(endpoint_id, {"sequence": 0, "frames": deque(maxlen=100), "last_frame_ts": 0.0})
        state["sequence"] += 1
        state["last_frame_ts"] = time.monotonic()
        state["frames"].append((state["sequence"], bytes(frame or b"")))


def sound_card_input_frame_state(endpoint_id, after_sequence=0):
    with sound_card_input_frame_lock:
        state = sound_card_input_frames.get(str(endpoint_id or "").strip())
        if not state:
            return None, None, 0.0
        frame = (None, None)
        if state["frames"] and state["sequence"] > after_sequence:
            available = [item for item in state["frames"] if item[0] > after_sequence]
            if len(available) > 5:
                available = available[-5:]
            if available:
                frame = available[0]
        return frame[0], frame[1], state["last_frame_ts"]


class SoundCardInputCapture:
    def __init__(self, device_id):
        self.device_id = str(device_id or "").strip()
        self.frame_key = f"device:{self.device_id}"
        self.stop_event = threading.Event()
        self.process = None
        self.references = 0
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        reported_audio = False
        while not self.stop_event.is_set():
            process = None
            try:
                process = subprocess.Popen(["arecord", "-q", "-D", self.device_id, "-t", "raw", "-f", "S16_LE", "-r", str(ENDPOINT_PCM_SAMPLE_RATE), "-c", str(ENDPOINT_PCM_CHANNELS), "--period-size", str(ENDPOINT_PCM_SAMPLES_PER_CHANNEL), "--buffer-size", str(ENDPOINT_PCM_SAMPLES_PER_CHANNEL * 2), "-"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
                self.process = process
                log(f"sound card input capture reserved device={self.device_id}")
                while not self.stop_event.is_set() and process.poll() is None:
                    frame = sound_card_read_exact(process.stdout, ENDPOINT_PCM_FRAME_BYTES, self.stop_event, process)
                    if frame is None:
                        break
                    sound_card_publish_input_frame(self.frame_key, frame)
                    if not reported_audio:
                        samples = struct.unpack("<1920h", frame)
                        peak = max((abs(sample) for sample in samples), default=0)
                        log(f"sound card input capture received first frame device={self.device_id} peak={peak}")
                        reported_audio = True
                if process.poll() is not None and process.stderr is not None:
                    detail = process.stderr.read().decode("utf-8", "replace").strip()
                    log(f"sound card input capture stopped device={self.device_id} exit={process.returncode} detail={detail or 'none'}")
            except Exception as exc:
                log(f"sound card input capture failed device={self.device_id}: {exc}")
            finally:
                self.process = None
                if process is not None:
                    try:
                        if process.poll() is None:
                            process.terminate()
                    except Exception:
                        pass
                    try:
                        process.wait(timeout=1)
                    except Exception:
                        try:
                            process.kill()
                            process.wait(timeout=1)
                        except Exception:
                            pass
                    for stream in (process.stdout, process.stderr):
                        if stream is not None:
                            try:
                                stream.close()
                            except Exception:
                                pass
            self.stop_event.wait(STANDBY_RECONNECT_BACKOFF)

    def read_frame(self, after_sequence=0, stop_event=None, timeout=0.1):
        deadline = time.monotonic() + max(0.0, float(timeout))
        while not self.stop_event.is_set() and not (stop_event and stop_event.is_set()):
            sequence, frame, frame_ts = sound_card_input_frame_state(self.frame_key, after_sequence)
            if sequence is not None:
                return sequence, frame, frame_ts
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if stop_event is not None:
                stop_event.wait(min(0.02, remaining))
            else:
                self.stop_event.wait(min(0.02, remaining))
        return None, None, 0.0

    def stop(self):
        self.stop_event.set()
        process = self.process
        if process is not None:
            try:
                process.terminate()
            except Exception:
                pass


def sound_card_input_capture_acquire(device_id):
    device_id = str(device_id or "").strip()
    if not device_id:
        raise ValueError("Select an audio input device.")
    with sound_card_capture_lock:
        capture = sound_card_captures.get(device_id)
        if capture is None or capture.stop_event.is_set():
            capture = SoundCardInputCapture(device_id)
            sound_card_captures[device_id] = capture
        capture.references += 1
        return capture


def sound_card_input_capture_release(capture):
    if capture is None:
        return
    with sound_card_capture_lock:
        capture.references = max(0, capture.references - 1)
        if capture.references:
            return
        if sound_card_captures.get(capture.device_id) is capture:
            sound_card_captures.pop(capture.device_id, None)
    capture.stop()


def sound_card_input_worker_active(endpoint_id):
    row_id = str(endpoint_id or "").strip()
    runtime = globals().get("sound_card_runtime")
    if not row_id or runtime is None:
        return False
    with runtime.lock:
        if row_id not in runtime.input_workers:
            return False
    _sequence, _frame, frame_ts = sound_card_input_frame_state(row_id)
    return frame_ts > 0 and time.monotonic() - frame_ts < STANDBY_HEALTHY_WINDOW


def sound_card_input_endpoint_for_device(device_id):
    device_id = str(device_id or "").strip()
    runtime = globals().get("sound_card_runtime")
    if not device_id or runtime is None:
        return ""
    for row in sound_card_rows():
        if str(row.get("direction") or "output").strip().lower() != "input":
            continue
        config = sound_card_input_config(row)
        row_id = str(row.get("id") or "")
        if config.get("enabled", True) and str(config.get("device_id") or "").strip() == device_id:
            return row_id
    return ""


def sound_card_read_exact(stream, size, stop_event, process):
    data = bytearray()
    while len(data) < size and not stop_event.is_set():
        try:
            ready, _, _ = select.select([stream], [], [], 0.1)
        except (OSError, ValueError):
            return None
        if not ready:
            if process.poll() is not None:
                return None
            continue
        chunk = stream.read(size - len(data))
        if not chunk:
            return None
        data.extend(chunk)
    return bytes(data) if len(data) == size else None


def sound_card_gpio_open(device, line, bias):
    device = str(device or "").strip()
    if not device:
        return None, None
    try:
        import gpiod
        if hasattr(gpiod, "request_lines"):
            settings_type = gpiod.LineSettings
            direction = gpiod.line.Direction.INPUT
            bias_value = {
                "auto": gpiod.line.Bias.AS_IS,
                "pull_up": gpiod.line.Bias.PULL_UP,
                "pull_down": gpiod.line.Bias.PULL_DOWN,
                "disabled": gpiod.line.Bias.DISABLED,
            }.get(str(bias or "auto"), gpiod.line.Bias.AS_IS)
            request = gpiod.request_lines(device, consumer="Open Paging Server", config={int(line): settings_type(direction=direction, bias=bias_value)})
            return request, lambda handle: handle.get_value(int(line)) == gpiod.line.Value.ACTIVE
        chip = gpiod.Chip(device)
        gpio_line = chip.get_line(int(line))
        gpio_line.request(consumer="Open Paging Server", type=gpiod.LINE_REQ_DIR_IN)
        return (chip, gpio_line), lambda handle: bool(handle[1].get_value())
    except Exception:
        return None, None


class BuiltinSoundCardWeb:
    def forms(self):
        return {
            "output": {"label": "Audio out (Line-out)", "description": "Send broadcasts from Open Paging Server to a listening device such as speakers"},
            "input": {"label": "Audio in (Line-in)", "description": "Rebroadcast audio from other devices or systems to Open Paging Server"},
        }

    def render_form(self, form_type, request, conn_factory, page, user):
        ensure_sound_card_schema()
        if not sound_system_is_enabled():
            return page(SOUND_CARD_NAME, "<p>Sound system is disabled.</p>", "endpoints", user, status=403)
        error = ""
        values = {"device_token": request.form.get("device_token", ""), "device_name": request.form.get("device_name", "")}
        direction = "input" if form_type == "input" else "output"
        if request.method == "POST":
            try:
                token = str(values["device_token"] or "").strip()
                name = str(values["device_name"] or "").strip()
                if not token or not name:
                    raise ValueError("Select an audio input." if direction == "input" else "Select an audio output.")
                if direction == "input":
                    config = sound_card_input_config_from_request(request)
                    sip_execute(f"INSERT INTO `{SOUND_CARD_TABLE}` (`device_token`, `device_name`, `direction`, `config_json`) VALUES (%s,%s,'input',%s)", (token, name, json.dumps(config)))
                else:
                    config = sound_card_output_config_from_request(request)
                    sip_execute(f"INSERT INTO `{SOUND_CARD_TABLE}` (`device_token`, `device_name`, `direction`, `config_json`) VALUES (%s,%s,'output',%s)", (token, name, json.dumps(config)))
                return page("Endpoint Saved", "<script>window.top.location.href='/admin/manage-endpoints'</script><p>Endpoint saved.</p>", "endpoints", user)
            except ValueError as exc:
                error = str(exc)
            except Exception as exc:
                error = "That audio output has already been added." if "duplicate" in str(exc).lower() else str(exc)
            values["config_json"] = json.dumps(
                sound_card_input_config_from_request(request, validate=False)
                if direction == "input" else request.form.to_dict(flat=True)
            )
        body = (
            sound_card_input_form_html(values, error, theme=user.get("theme"), accent_color=user.get("accent_color"))
            if direction == "input" else sound_card_form_html(values, error)
        )
        return page(self.forms()[form_type]["label"], sip_form_frame(body), "endpoints", user)

    def render_action(self, action, endpoint_id, request, conn_factory, page, user):
        ensure_sound_card_schema()
        kind, _, row_id = str(endpoint_id or "").partition("-")
        if action not in {"edit", "delete"} or kind not in {"output", "input"} or not row_id.isdigit():
            return page("Endpoint Action", "<h1>Invalid endpoint action</h1>", "endpoints", user, status=400)
        row = sound_card_row(row_id)
        if not row:
            return page("Endpoint Action", "<h1>Endpoint not found</h1>", "endpoints", user, status=404)
        error = ""
        if request.method == "POST":
            if action == "delete":
                sip_execute(f"DELETE FROM `{SOUND_CARD_TABLE}` WHERE id=%s", (row_id,))
                return page("Endpoint Saved", "<script>window.top.location.href='/admin/manage-endpoints'</script><p>Endpoint deleted.</p>", "endpoints", user)
            try:
                if kind == "input":
                    token = str(request.form.get("device_token") or "").strip()
                    name = str(request.form.get("device_name") or "").strip()
                    if not token or not name:
                        raise ValueError("Select an audio input.")
                    config = sound_card_input_config_from_request(
                        request, existing_tone_rules=sound_card_input_config(row).get("tone_rules") or (),
                    )
                    sip_execute(f"UPDATE `{SOUND_CARD_TABLE}` SET device_token=%s, device_name=%s, config_json=%s WHERE id=%s", (token, name, json.dumps(config), row_id))
                    return page("Endpoint Saved", "<script>window.top.location.href='/admin/manage-endpoints'</script><p>Endpoint saved.</p>", "endpoints", user)
                token = str(request.form.get("device_token") or "").strip()
                name = str(request.form.get("device_name") or "").strip()
                if not token or not name:
                    raise ValueError("Select an audio output.")
                volume_value = request.form.get("volume")
                if volume_value not in (None, ""):
                    try:
                        volume_number = int(volume_value)
                    except (TypeError, ValueError):
                        raise ValueError("Choose a system output level from 0 to 100.")
                    if not 0 <= volume_number <= 100:
                        raise ValueError("Choose a system output level from 0 to 100.")
                    selected_device = sound_card_resolve_device(token, name, probe=False)
                    if selected_device is None:
                        raise ValueError("The selected audio output is disconnected.")
                    sound_card_set_alsa_volume(selected_device, volume_number)
                config = sound_card_output_config_from_request(request)
                sip_execute(
                    f"UPDATE `{SOUND_CARD_TABLE}` SET device_token=%s, device_name=%s, config_json=%s WHERE id=%s",
                    (token, name, json.dumps(config), row_id),
                )
                return page("Endpoint Saved", "<script>window.top.location.href='/admin/manage-endpoints'</script><p>Endpoint saved.</p>", "endpoints", user)
            except ValueError as exc:
                error = str(exc)
            except Exception as exc:
                error = "That audio output has already been added." if "duplicate" in str(exc).lower() else str(exc)
            row.update({
                "device_token": request.form.get("device_token", ""),
                "device_name": request.form.get("device_name", ""),
                "volume": request.form.get("volume", ""),
                "config_json": json.dumps(
                    sound_card_input_config_from_request(request, validate=False)
                    if kind == "input" else request.form.to_dict(flat=True)
                ),
            })
        if action == "delete":
            body = f'<form method="post" class="grid surface"><p class="meta">Delete {h(row.get("device_name") or endpoint_id)}?</p><button class="danger" type="submit">Delete Endpoint</button></form>'
        else:
            body = (
                sound_card_input_form_html(row, error, theme=user.get("theme"), accent_color=user.get("accent_color"))
                if kind == "input" else sound_card_form_html(row, error)
            )
        return page("Endpoint Action", sip_form_frame(body), "endpoints", user)

    def render_settings(self, request, conn_factory, page, user):
        return page(SOUND_CARD_NAME, "<p>No additional settings are required for Sound card.</p>", "endpoints", user)


class SoundCardPlayback:
    def __init__(self, row, internal_codec, linein_gain="0"):
        self.row = row
        self.codec = normalize_internal_streaming_codec(internal_codec)
        self.linein_gain = multicast_rtp_clean_gain(linein_gain, "0")
        self.channels = 2 if self.codec == INTERNAL_STREAMING_CODEC_PCM else 1
        self.sample_rate = 48000 if self.channels == 2 else 8000
        self.pending = bytearray()
        self.lock = threading.Lock()
        self.closed = False
        device_info = sound_card_resolve_device(row.get("device_token"), row.get("device_name"), probe=False)
        if device_info is None:
            raise RuntimeError("Audio output is disconnected")
        self.backend = device_info.get("backend") or "miniaudio"
        self.process = None
        self.device = None
        self.generator = None
        if self.backend == "alsa":
            period_frames = max(1, int(self.sample_rate * ENDPOINT_PCM_FRAME_MS / 1000))
            buffer_frames = period_frames * 2
            self.process = subprocess.Popen(
                [
                    "aplay", "-q", "-D", device_info["alsa_device"],
                    "-t", "raw", "-f", "S16_LE",
                    "-r", str(self.sample_rate), "-c", str(self.channels),
                    "--period-size", str(period_frames),
                    "--buffer-size", str(buffer_frames),
                    "--start-delay", str(-ENDPOINT_PCM_FRAME_MS * 1000),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            time.sleep(0.05)
            if self.process.poll() is not None:
                detail = self.process.stderr.read().decode("utf-8", "replace").strip()
                raise RuntimeError(detail or "Audio output is disconnected")
        else:
            import miniaudio
            self.device = miniaudio.PlaybackDevice(
                output_format=miniaudio.SampleFormat.SIGNED16,
                nchannels=self.channels,
                sample_rate=self.sample_rate,
                buffersize_msec=40,
                device_id=device_info["device_id"],
                app_name="Open Paging Server",
            )
            self.generator = self._audio_generator()
            next(self.generator)
            self.device.start(self.generator)

    def _audio_generator(self):
        required_frames = yield b""
        while not self.closed:
            byte_count = max(1, int(required_frames or 1)) * self.channels * 2
            with self.lock:
                data = bytes(self.pending[:byte_count])
                del self.pending[:byte_count]
            if len(data) < byte_count:
                data += b"\x00" * (byte_count - len(data))
            required_frames = yield data

    def write(self, chunk):
        data = bytes(chunk or b"")
        if self.codec == INTERNAL_STREAMING_CODEC_PCMU:
            if self.linein_gain != "0":
                data = apply_gain_ulaw_frame(data, self.linein_gain)
            data = b"".join(ULAW_TO_PCM16LE_TABLE[value] for value in data)
        elif self.linein_gain != "0":
            data = apply_gain_endpoint_pcm_frame(data, self.linein_gain)
        if self.backend == "alsa":
            if self.process is None or self.process.poll() is not None or self.process.stdin is None:
                raise RuntimeError("Audio output disconnected during playback")
            self.process.stdin.write(data)
            self.process.stdin.flush()
            return
        with self.lock:
            self.pending.extend(data)
            max_bytes = int(self.sample_rate * self.channels * 2 * 0.2)
            if len(self.pending) > max_bytes:
                drop_bytes = len(self.pending) - max_bytes
                drop_bytes -= drop_bytes % (self.channels * 2)
                if drop_bytes:
                    del self.pending[:drop_bytes]

    def close(self):
        self.closed = True
        if self.process is not None:
            try:
                if self.process.stdin is not None:
                    self.process.stdin.close()
            except Exception:
                pass
            try:
                self.process.wait(timeout=1)
            except Exception:
                try:
                    self.process.terminate()
                except Exception:
                    pass
            return
        try:
            if self.device is not None:
                self.device.stop()
        except Exception:
            pass
        try:
            if self.device is not None:
                self.device.close()
        except Exception:
            pass


class SoundCardStandbyOutput:
    def __init__(self, row, on_idle):
        self.row_id = str(row.get("id") or "")
        self.key = self.row_id
        self.lock = threading.Lock()
        self.playback = SoundCardPlayback(row, INTERNAL_STREAMING_CODEC_PCM)
        self.standby = build_standby_engine(sound_card_output_standby_row(row))
        self.sources = {}
        self.active_broadcasts = {}
        self.active_check_at = 0.0
        self.last_active = time.monotonic()
        self.stop_event = threading.Event()
        self.on_idle = on_idle
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def is_streaming_audio(self):
        with self.lock:
            return bool(self.sources) or (self.standby is not None and self.standby.mode == "rebroadcast")

    def update_config(self, row):
        config_row = sound_card_output_standby_row(row)
        new_key = standby_config_key(config_row)
        with self.lock:
            current = self.standby
            current_key = current.config_key if current is not None else None
            current_stream = current.stream_key if current is not None else None
        new_stream = standby_stream_key(config_row)
        if new_key == current_key:
            return
        if current is not None and new_stream is not None and new_stream == current_stream:
            current.apply_live(config_row)
            return
        engine = build_standby_engine(config_row)
        with self.lock:
            old = self.standby
            self.standby = engine
        if old is not None:
            old.stop()

    def attach_source(self, stream_id, priority="Normal", klass="message", linein_gain="0"):
        source = MulticastRTPSource(priority=priority, klass=klass, instant_ready=True, linein_gain=linein_gain)
        with self.lock:
            if self.stop_event.is_set():
                return None
            previous = self.sources.pop(stream_id, None)
            self.sources[stream_id] = source
            self.last_active = time.monotonic()
        if previous is not None:
            previous.close()
        return source

    def detach_source(self, stream_id):
        with self.lock:
            source = self.sources.pop(stream_id, None)
        if source is not None:
            source.close()

    def finish_source(self, stream_id):
        with self.lock:
            source = self.sources.get(stream_id)
        if source is not None:
            source.close()

    def receive_audio(self, stream_id, chunk, codec):
        with self.lock:
            source = self.sources.get(stream_id)
        if source is not None:
            pcm = chunk if internal_streaming_uses_pcm(codec) else b"".join(
                ulaw_to_endpoint_pcm(chunk[offset:offset + ULAW_FRAME_BYTES].ljust(ULAW_FRAME_BYTES, b"\xff"))
                for offset in range(0, len(chunk), ULAW_FRAME_BYTES)
            )
            source.receive_audio(pcm)

    def queue_plugin_audio(self, pcm):
        source = MulticastRTPSource(instant_ready=True)
        source.partial_frame.extend(pcm)
        source.close()
        with self.lock:
            if self.stop_event.is_set() or sum(str(key).startswith("plugin:") for key in self.sources) >= 16:
                raise ValueError("The sound card output is busy.")
            self.sources[f"plugin:{uuid.uuid4().hex}"] = source

    def register_broadcast(self, broadcast_id, priority, klass, metadata):
        broadcast_id = str(broadcast_id or "").strip()
        if not broadcast_id:
            return
        meta = metadata or {}
        expires_at = sip_parse_datetime_value(meta.get("expires"))
        try:
            record = fetch_active_broadcast(broadcast_id)
        except Exception:
            record = None
        confirmed = isinstance(record, dict) and str(record.get("delivery") or "").strip().lower() not in {"expired", "cancelled"}
        with self.lock:
            existing = self.active_broadcasts.get(broadcast_id)
            self.active_broadcasts[broadcast_id] = {"priority": priority if priority in VALID_MESSAGE_PRIORITIES else "Normal", "klass": klass, "expires_at": expires_at, "registered_at": time.monotonic(), "confirmed": confirmed or bool(existing and existing.get("confirmed"))}
            self.active_check_at = 0.0

    def current_active_broadcasts(self):
        with self.lock:
            items = list(self.active_broadcasts.items())
            do_check = time.monotonic() >= self.active_check_at
            if do_check:
                self.active_check_at = time.monotonic() + 1.0
        now_mono = time.monotonic()
        now_dt = datetime.now()
        alive = []
        drop = []
        for bid, info in items:
            if info.get("expires_at") is not None and now_dt >= info["expires_at"]:
                drop.append(bid)
                continue
            if do_check:
                try:
                    record = fetch_active_broadcast(bid)
                except Exception:
                    record = False
                if record is None:
                    if info.get("confirmed") or now_mono - info.get("registered_at", now_mono) >= 15:
                        drop.append(bid)
                        continue
                elif isinstance(record, dict):
                    if str(record.get("delivery") or "").strip().lower() in {"expired", "cancelled"}:
                        drop.append(bid)
                        continue
                    info["confirmed"] = True
            alive.append(info)
        if drop:
            with self.lock:
                for bid in drop:
                    self.active_broadcasts.pop(bid, None)
        return alive

    def compose(self, message_frames, standby):
        in_effect = bool(self.sources)
        audio_priority = None
        lifetime_priority = None
        dominant_class = None
        best_audio = None
        best_any = None
        with self.lock:
            sources = list(self.sources.items())
        for stream_id, source in sources:
            frame, finished = source.next_frame()
            if finished:
                with self.lock:
                    if self.sources.get(stream_id) is source:
                        del self.sources[stream_id]
            if frame is not None:
                message_frames.append(frame)
                order = MESSAGE_PRIORITY_ORDER.get(source.priority, 1)
                if audio_priority is None or order > audio_priority[0]:
                    audio_priority = (order, source.priority)
                if best_audio is None or order > best_audio:
                    best_audio = order
                    dominant_class = source.klass
            order = MESSAGE_PRIORITY_ORDER.get(source.priority, 1)
            if lifetime_priority is None or order > lifetime_priority:
                lifetime_priority = order
            if best_any is None or order > best_any:
                best_any = order
                if dominant_class is None:
                    dominant_class = source.klass
        audio_order = audio_priority[0] if audio_priority is not None else None
        for info in self.current_active_broadcasts():
            in_effect = True
            order = MESSAGE_PRIORITY_ORDER.get(info.get("priority"), 1)
            if lifetime_priority is None or order > lifetime_priority:
                lifetime_priority = order
        return MulticastRTPEndpointChannel.compose_frame(self, standby, message_frames, in_effect, dominant_class, audio_order, lifetime_priority)

    def run(self):
        next_send = time.monotonic()
        try:
            while not self.stop_event.is_set():
                with self.lock:
                    standby = self.standby
                    has_sources = bool(self.sources)
                frame = self.compose([], standby)
                if frame is None:
                    frame = MULTICAST_RTP_SILENCE_FRAME
                try:
                    self.playback.write(frame)
                except Exception as exc:
                    log(f"sound card standby playback error endpoint={self.row_id}: {exc}")
                    break
                if has_sources:
                    self.last_active = time.monotonic()
                elif time.monotonic() - self.last_active >= MULTICAST_RTP_IDLE_SECONDS:
                    with self.lock:
                        if self.standby is None and not self.sources:
                            self.stop_event.set()
                next_send += MULTICAST_RTP_FRAME_MS / 1000.0
                delay = next_send - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                else:
                    next_send = time.monotonic()
        finally:
            with self.lock:
                self.stop_event.set()
                standby = self.standby
                self.standby = None
            self.playback.close()
            if standby is not None:
                standby.stop()
            self.on_idle(self.row_id, self)

    def stop(self):
        self.stop_event.set()
        with self.lock:
            standby = self.standby
            self.standby = None
            sources = list(self.sources.values())
        for source in sources:
            source.close()
        if standby is not None:
            standby.stop()


def sound_card_output_standby_row(row):
    normalized = dict(row or {})
    normalized.update(sound_card_output_config(row))
    return normalized


class BuiltinSoundCardModule:
    def __init__(self):
        self.lock = threading.Lock()
        self.streams = {}
        self.output_channels = {}
        self.input_workers = {}
        self.input_worker_stop = threading.Event()
        self.output_manager_stop = threading.Event()
        self.input_manager = threading.Thread(target=self._manage_inputs, daemon=True)
        self.output_manager = threading.Thread(target=self._manage_outputs, daemon=True)
        self.input_manager.start()
        self.output_manager.start()

    def ensure_output_channel(self, row):
        row_id = str(row["id"])
        with self.lock:
            channel = self.output_channels.get(row_id)
            if channel is not None:
                return None if channel.stop_event.is_set() else channel
            try:
                channel = SoundCardStandbyOutput(row, self._remove_output_channel)
            except Exception as exc:
                log(f"sound card output start failed endpoint={row_id}: {exc}")
                return None
            self.output_channels[row_id] = channel
            return channel

    def _manage_outputs(self):
        while not self.output_manager_stop.is_set():
            try:
                rows = [row for row in sound_card_rows() if str(row.get("direction") or "output") == "output"] if sound_system_is_enabled() else []
                wanted = {str(row["id"]): row for row in rows}
                with self.lock:
                    current = dict(self.output_channels)
                for row_id, row in wanted.items():
                    config_row = sound_card_output_standby_row(row)
                    channel = current.get(row_id)
                    if channel is None and standby_config_key(config_row) is not None:
                        channel = self.ensure_output_channel(row)
                    if channel is not None and not channel.stop_event.is_set():
                        channel.update_config(config_row)
                for row_id, channel in current.items():
                    if row_id not in wanted:
                        channel.stop()
            except Exception as exc:
                log(f"sound card output standby manager error: {exc}")
            self.output_manager_stop.wait(2)

    def _remove_output_channel(self, row_id, channel):
        with self.lock:
            if self.output_channels.get(str(row_id)) is channel:
                self.output_channels.pop(str(row_id), None)

    def _manage_inputs(self):
        while not self.input_worker_stop.is_set():
            try:
                rows = [row for row in sound_card_rows() if str(row.get("direction") or "output") == "input"] if sound_system_is_enabled() else []
                wanted = {str(row.get("id")): row for row in rows}
                with self.lock:
                    for row_id in list(self.input_workers):
                        row = wanted.get(row_id)
                        config = sound_card_input_config(row) if row else {}
                        signature = str((row or {}).get("config_json") or "") + str((row or {}).get("device_token") or "")
                        if row_id not in wanted or not config.get("enabled", True) or self.input_workers[row_id].get("signature") != signature:
                            self.input_workers[row_id]["stop"].set()
                            del self.input_workers[row_id]
                    for row_id, row in wanted.items():
                        config = sound_card_input_config(row)
                        if not config.get("enabled", True) or row_id in self.input_workers:
                            continue
                        stop_event = threading.Event()
                        worker = threading.Thread(target=self._run_input, args=(row, config, stop_event), daemon=True)
                        signature = str(row.get("config_json") or "") + str(row.get("device_token") or "")
                        self.input_workers[row_id] = {"stop": stop_event, "thread": worker, "signature": signature}
                        worker.start()
            except Exception as exc:
                log(f"sound card input manager error: {exc}")
            self.input_worker_stop.wait(2)

    def _run_input(self, row, config, stop_event):
        device = str(config.get("device_id") or "").strip()
        if not device:
            return
        process = None
        gpio_handle, gpio_read = sound_card_gpio_open(config.get("gpio_device"), config.get("gpio_line"), config.get("input_bias")) if config.get("detection_type") == "contact_closure" else (None, None)
        sessions = {}
        sessions_lock = threading.Lock()
        starting_groups = set()
        start_generations = {}
        triggered = set()
        start_retry_after = {}
        last_sound = 0.0
        loud_since = None
        mode = str(config.get("detection_type") or "sound_level")
        tone_rules = []
        if mode == "inband_tones":
            for rule in config.get("tone_rules") or []:
                direction = rule.get("direction") or "start"
                detectors = {}
                silence_seconds = None
                try:
                    detectors["start" if direction == "paging" else direction] = SoundInputToneSequence(rule)
                    if direction == "paging":
                        if rule.get("end_detection") == "silence":
                            silence_seconds = float(rule.get("end_silence_seconds", 15))
                        else:
                            detectors["end"] = SoundInputToneSequence({
                                "sequence": rule.get("end_sequence") or [],
                                "min_ms": rule.get("end_min_ms", 100),
                                "max_ms": rule.get("end_max_ms", ""),
                            })
                except (TypeError, ValueError):
                    continue
                if all(detector.steps and all(detector.steps) for detector in detectors.values()):
                    tone_rules.append((rule, detectors, silence_seconds))
        tone_detectors = [detector for _, detectors, _ in tone_rules for detector in detectors.values()]
        tone_patterns = sorted({step for detector in tone_detectors for step in detector.steps}, key=lambda step: (-len(step), step))
        if any(len(detector.steps) > 1 for detector in tone_detectors):
            tone_patterns.extend(
                pair for pair in map(sound_card_dtmf_frequencies, SOUND_INPUT_DTMF_KEYS) if pair not in tone_patterns
            )
        track_silence = any(
            seconds is not None
            or (rule.get("direction") == "message" and rule.get("play_confirmation_tone") and rule.get("confirmation_target"))
            for rule, _, seconds in tone_rules
        )
        input_silence = (None, 0.0)
        confirmation_lock = threading.Lock()
        cutoff_until_clear = False
        started_at = 0.0
        jack_available = True
        next_jack_check = 0.0
        enabled_days = set(config.get("schedule_days") or [])
        enabled_months = set(str(value) for value in config.get("schedule_months") or [])

        def schedule_active():
            if not config.get("schedule_enabled"):
                return True
            now = datetime.now()
            if now.strftime("%A") not in enabled_days or str(now.month) not in enabled_months:
                return False
            start = str(config.get("schedule_start") or "00:00")
            end = str(config.get("schedule_end") or "23:59")
            current = now.strftime("%H:%M")
            return start <= current <= end if start <= end else current >= start or current <= end

        def send_tone_message(rule):
            if stop_event.is_set() or not schedule_active():
                return
            try:
                groups, _ = apply_all_recipients_policy(sound_input_tone_recipients(rule))
                broadcast_id = input_module_send_message(
                    SOUND_CARD_MODULE, rule.get("message_id"), "0" if "0" in groups.split(".") else groups,
                    sender=str(row.get("device_name") or "Sound card"),
                )
            except Exception as exc:
                log(f"sound card input message send failed endpoint={row.get('id')}: {exc}")
                return
            confirmation_target = rule.get("confirmation_target")
            if not rule.get("play_confirmation_tone") or not confirmation_target:
                return
            try:
                while not stop_event.is_set():
                    delivery = sip_query_all("SELECT delivery FROM broadcasts WHERE id=%s", (broadcast_id,))
                    status = str(delivery[0].get("delivery") or "pending").lower() if delivery else ""
                    if status == "sent":
                        break
                    if status != "pending" or stop_event.wait(0.5):
                        return
                while not stop_event.is_set():
                    with confirmation_lock:
                        silent_since, last_frame_at = input_silence
                        now = time.monotonic()
                        if silent_since is not None and now - silent_since >= 2 and now - last_frame_at <= 0.25:
                            play_sound_input_confirmation(confirmation_target, stop_event)
                            return
                    stop_event.wait(0.05)
            except Exception as exc:
                log(f"sound card input confirmation failed broadcast={broadcast_id} endpoint={confirmation_target}: {exc}")

        def start_group(group):
            group = str(group or "").strip()
            if not group or not schedule_active() or cutoff_until_clear or time.monotonic() < start_retry_after.get(group, 0):
                return
            with sessions_lock:
                if group in sessions or group in starting_groups:
                    return
                starting_groups.add(group)
                generation = start_generations.get(group, 0) + 1
                start_generations[group] = generation

            def start_session():
                nonlocal started_at
                session = None
                try:
                    from livepaged import WebLivePageSession
                    session = WebLivePageSession("127.0.0.1", 0, group_id=group, sender=str(row.get("device_name") or "Sound card"), source_codec=configured_internal_streaming_codec())
                    session.skip_page_tones = bool(config.get("skip_page_tones", True))
                    session.skip_post_tones = session.skip_page_tones
                    session.broadcast_name = (str(config.get("broadcast_name") or "").strip() or "Broadcast") if session.skip_page_tones else "Live Page"
                    session.sender = str(row.get("device_name") or "Sound card")
                    session.broadcast_type = "Line-in"
                    session.preflight()
                    session.enable_livepage_tracking()
                    if session.pre_tones:
                        session.web_audio_thread = threading.Thread(target=session.play_pre_tones, daemon=True)
                        session.web_audio_thread.start()
                    with sessions_lock:
                        if start_generations.get(group) != generation or stop_event.is_set() or not schedule_active() or cutoff_until_clear:
                            keep_session = False
                        else:
                            keep_session = True
                            was_empty = not sessions
                            sessions[group] = session
                            if was_empty:
                                started_at = time.monotonic()
                    if keep_session:
                        start_retry_after.pop(group, None)
                    else:
                        session.stop()
                except Exception as exc:
                    start_retry_after[group] = time.monotonic() + 3
                    if session is not None:
                        session.stop()
                    log(f"sound card input live page start failed endpoint={row.get('id')} group={group}: {exc}")
                finally:
                    with sessions_lock:
                        if start_generations.get(group) == generation:
                            starting_groups.discard(group)

            threading.Thread(target=start_session, daemon=True).start()

        def active_sessions():
            with sessions_lock:
                return list(sessions.items())

        def stop_group(group):
            group = str(group or "").strip()
            with sessions_lock:
                start_generations[group] = start_generations.get(group, 0) + 1
                starting_groups.discard(group)
                session = sessions.pop(group, None)
            if session is not None:
                try:
                    session.finish_page()
                except Exception as exc:
                    log(f"sound card input live page stop failed endpoint={row.get('id')}: {exc}")

        capture = None
        capture_sequence = 0
        last_tone_frame_at = 0.0
        try:
            capture = sound_card_input_capture_acquire(device)
            while not stop_event.is_set() and sound_system_is_enabled():
                sequence, chunk, frame_ts = capture.read_frame(capture_sequence, stop_event, 0.1)
                if chunk is None:
                    if active_sessions() and (frame_ts <= 0 or time.monotonic() - frame_ts >= STANDBY_HEALTHY_WINDOW):
                        for group, _session in active_sessions():
                            stop_group(group)
                        triggered.clear()
                        cutoff_until_clear = False
                    continue
                capture_sequence = sequence
                sound_card_publish_input_frame(row.get("id"), chunk)
                samples = struct.unpack("<1920h", chunk)
                mono_samples = sound_card_pcm48_stereo_to_mono8(chunk)
                peak = max((abs(value) for value in samples), default=0)
                db = max(0, 96 + 20 * math.log10(max(peak, 1) / 32768))
                now = time.monotonic()
                if track_silence:
                    silent_since, last_frame_at = input_silence
                    if peak <= 1:
                        if silent_since is None or now - last_frame_at > 0.25:
                            silent_since = now
                    else:
                        silent_since = None
                    input_silence = (silent_since, now)
                if mode == "jack_detection" and now >= next_jack_check:
                    jack_available = sound_card_alsa_jack_available(device)
                    next_jack_check = now + 1
                active_schedule = schedule_active()
                if not active_schedule:
                    for group, _session in active_sessions():
                        stop_group(group)
                    triggered.clear()
                    loud_since = None
                    cutoff_until_clear = mode != "inband_tones"
                    for detector in tone_detectors:
                        detector.reset()
                    continue
                if mode == "sound_level":
                    minimum = float(config.get("minimum_db", 35))
                    threshold = minimum
                    maximum = config.get("maximum_db")
                    too_loud = maximum not in (None, "") and db > float(maximum)
                    if too_loud:
                        for group, _session in active_sessions():
                            stop_group(group)
                        triggered.clear()
                        loud_since = None
                        cutoff_until_clear = True
                    if db >= threshold and not too_loud:
                        loud_since = loud_since or now
                        last_sound = now
                        delay = max(0, float(config.get("activation_delay_ms", 150)) / 1000)
                        if now - loud_since >= delay and not cutoff_until_clear:
                            for group in config.get("recipients") or []:
                                start_group(group)
                            triggered = {group for group, _session in active_sessions()}
                    else:
                        loud_since = None
                    if now - last_sound >= max(0, float(config.get("silence_timeout", 5))):
                        for group, _session in active_sessions():
                            stop_group(group)
                        triggered.clear()
                        cutoff_until_clear = False
                elif mode == "jack_detection":
                    if not jack_available:
                        for group, _session in active_sessions():
                            stop_group(group)
                        cutoff_until_clear = False
                    elif not active_sessions() and not cutoff_until_clear:
                        for group in config.get("recipients") or []:
                            start_group(group)
                elif mode == "inband_tones":
                    if now - last_tone_frame_at > 0.25:
                        for detector in tone_detectors:
                            detector.reset()
                    last_tone_frame_at = now
                    detected_tone = next((step for step in tone_patterns if sound_card_tone_detect(mono_samples, step)), None)
                    silent_since, _ = input_silence
                    for rule, detectors, silence_seconds in tone_rules:
                        actions = [action for action, detector in detectors.items() if detector.detect(detected_tone, now)]
                        if silence_seconds is not None and silent_since is not None and now - silent_since >= silence_seconds:
                            actions.append("end")
                        if not actions:
                            continue
                        direction = actions[0]
                        if direction == "message":
                            threading.Thread(target=send_tone_message, args=(rule,), daemon=True).start()
                            continue
                        groups = sound_input_tone_recipients(rule)
                        if "end" in actions and rule.get("direction") == "paging":
                            with sessions_lock:
                                page_active = any(str(group) in sessions or str(group) in starting_groups for group in groups)
                            if page_active or cutoff_until_clear:
                                direction = "end"
                            elif direction == "end":
                                continue
                        for group in groups:
                            if direction == "start" and not cutoff_until_clear:
                                start_group(group)
                            elif direction == "end":
                                stop_group(group)
                                cutoff_until_clear = False
                                triggered = {item for item in triggered if not item.startswith(f"{group}:start:")}
                    last_sound = now if peak > 100 else last_sound
                elif mode == "contact_closure":
                    try:
                        if gpio_read is not None:
                            high = bool(gpio_read(gpio_handle))
                        else:
                            line = int(config.get("gpio_line"))
                            device_path = str(config.get("gpio_device") or "")
                            value_path = Path(device_path) / "value" if device_path.startswith("/sys/class/gpio/gpio") else Path("/sys/class/gpio") / f"gpio{line}" / "value"
                            high = value_path.exists() and value_path.read_text().strip() == "1"
                        closed = high if config.get("contact_type") == "normally_closed" else not high
                    except Exception:
                        closed = False
                    if closed:
                        for group in config.get("recipients") or []:
                            start_group(group)
                    else:
                        for group, _session in active_sessions():
                            stop_group(group)
                        cutoff_until_clear = False
                maximum_duration = float(config.get("maximum_duration") or 0)
                current_sessions = active_sessions()
                if maximum_duration > 0 and current_sessions and now - started_at >= maximum_duration:
                    for group, _session in current_sessions:
                        stop_group(group)
                    cutoff_until_clear = True
                current_sessions = active_sessions()
                if current_sessions and not schedule_active():
                    for group, _session in current_sessions:
                        stop_group(group)
                current_sessions = active_sessions()
                if current_sessions:
                    from endpoints import LINEAR_TO_ULAW_TABLE
                    ulaw_frame = bytes(LINEAR_TO_ULAW_TABLE[value & 0xffff] for value in mono_samples)
                    for _group, session in current_sessions:
                        session.forward_linein_source_pcm(chunk, ulaw_frame)
        finally:
            if capture is not None:
                sound_card_input_capture_release(capture)
            for group, _session in active_sessions():
                stop_group(group)
            if gpio_handle is not None:
                try:
                    if hasattr(gpio_handle, "release"):
                        gpio_handle.release()
                    elif isinstance(gpio_handle, tuple):
                        gpio_handle[1].release()
                        gpio_handle[0].close()
                except Exception:
                    pass

    def get_endpoint_status(self):
        return get_sound_card_endpoint_status()

    def clear_endpoints(self):
        with self.lock:
            streams = list(self.streams.values())
            self.streams.clear()
            workers = list(self.input_workers.values())
            self.input_workers.clear()
            output_channels = list(self.output_channels.values())
            self.output_channels.clear()
        for worker in workers:
            worker["stop"].set()
        for entries in streams:
            for channel, stream_id, _codec in entries:
                channel.detach_source(stream_id)
        for channel in output_channels:
            channel.stop()

    def handle_dispatch(self, action, stream_id, msg_id, sub_targets, metadata=None, *, exact_targets=False):
        if action not in {"prepare_audio", "prepare_livepage"}:
            return
        if not sound_system_is_enabled():
            mark_failed(SOUND_CARD_MODULE, stream_id)
            return
        rows = sound_card_rows_for_targets(sub_targets, exact=exact_targets)
        codec = (metadata or {}).get("internal_streaming_codec") or configured_internal_streaming_codec()
        outputs = []
        failed = False
        for row in rows:
            channel = self.ensure_output_channel(row)
            if channel is not None:
                priority = multicast_priority_value(metadata or {})
                klass = multicast_broadcast_class(action, metadata or {}, msg_id)
                source = channel.attach_source(stream_id, priority, klass, linein_gain="0")
                if source is not None:
                    channel.register_broadcast(msg_id, priority, klass, metadata or {})
                    outputs.append((channel, stream_id, codec))
                    continue
            failed = True
            log(f"sound card unavailable endpoint={row.get('id')} stream={stream_id}")
        with self.lock:
            old = self.streams.pop(stream_id, [])
            self.streams[stream_id] = outputs
        for channel, source_id, _codec in old:
            if not any(replacement[0] is channel for replacement in outputs):
                channel.detach_source(source_id)
        if outputs:
            mark_ready(SOUND_CARD_MODULE, stream_id)
        else:
            mark_failed(SOUND_CARD_MODULE, stream_id)
        if failed and outputs:
            log(f"sound card stream partially failed stream={stream_id}")

    def receive_audio(self, chunk, stream_id):
        with self.lock:
            outputs = list(self.streams.get(stream_id, []))
        for channel, source_id, codec in outputs:
            channel.receive_audio(source_id, chunk, codec)

    def end_stream(self, stream_id):
        with self.lock:
            outputs = self.streams.pop(stream_id, [])
        for channel, source_id, _codec in outputs:
            channel.finish_source(source_id)

    def shutdown(self):
        self.input_worker_stop.set()
        self.output_manager_stop.set()
        self.clear_endpoints()


def ensure_builtin_modules_loaded():
    global siptrunks_runtime, multicast_rtp_runtime, http_request_runtime, service_monitor_runtime, sound_card_runtime
    if siptrunks_runtime is None:
        siptrunks_runtime = BuiltinSipTrunksRuntime()
    with loaded_modules_lock:
        loaded_modules["siptrunks"] = siptrunks_runtime
        if freepbx.enabled() and freepbx.MODULE not in loaded_modules:
            loaded_modules[freepbx.MODULE] = FreePBXRuntime()
        loaded_modules.setdefault("dialplan", DialplanRuntime())
        loaded_modules.setdefault(night_ringer.MODULE, NightRingerEndpoint())
        for module in DEVICE_MODULES:
            loaded_modules.setdefault(module, SpeakerRuntime(module))
        module_load_errors.pop("siptrunks", None)
    if multicast_rtp_runtime is None:
        multicast_rtp_runtime = BuiltinMulticastRTPModule()
    with loaded_modules_lock:
        loaded_modules[MULTICAST_RTP_MODULE] = multicast_rtp_runtime
        module_load_errors.pop(MULTICAST_RTP_MODULE, None)
    if http_request_runtime is None:
        http_request_runtime = BuiltinHttpRequestModule()
    with loaded_modules_lock:
        loaded_modules[HTTP_REQUEST_MODULE] = http_request_runtime
        module_load_errors.pop(HTTP_REQUEST_MODULE, None)
    if service_monitor_runtime is None:
        service_monitor_runtime = BuiltinServiceMonitorModule()
    with loaded_modules_lock:
        loaded_modules[SERVICE_MONITOR_MODULE] = service_monitor_runtime
        module_load_errors.pop(SERVICE_MONITOR_MODULE, None)
    if sound_card_runtime is None:
        sound_card_runtime = BuiltinSoundCardModule()
    with loaded_modules_lock:
        loaded_modules[SOUND_CARD_MODULE] = sound_card_runtime
        module_load_errors.pop(SOUND_CARD_MODULE, None)
        if web_widget.MODULE not in loaded_modules:
            loaded_modules[web_widget.MODULE] = web_widget.WebWidgetOutput(
                get_db_connection, get_dict_db_connection, fetch_broadcast, mark_ready, mark_failed,
            )
        module_load_errors.pop(web_widget.MODULE, None)
        if cap.MODULE not in loaded_modules:
            loaded_modules[cap.MODULE] = cap_endpoint.Output(sip_query_all, sip_execute, fetch_broadcast, mark_ready, log)
        module_load_errors.pop(cap.MODULE, None)
        if save_to_file.MODULE not in loaded_modules:
            loaded_modules[save_to_file.MODULE] = save_to_file.Output(
                sip_query_all, sip_execute, fetch_broadcast, mark_ready, mark_failed, log, ULAW_TO_PCM16LE_TABLE,
            )
        module_load_errors.pop(save_to_file.MODULE, None)


def load_endpoint_web_module(module, missing_ok=False):
    if module == freepbx.MODULE and freepbx.enabled():
        return FreePBXWeb()
    if module == night_ringer.MODULE:
        return NightRingerEndpoint()
    if module == "dialplan":
        return DialplanWeb()
    if module in DEVICE_MODULES:
        return SpeakerWeb(module)
    if module == "siptrunks":
        return BuiltinSipTrunksWeb()
    if module == MULTICAST_RTP_MODULE:
        return BuiltinMulticastRTPWeb()
    if module == HTTP_REQUEST_MODULE:
        return BuiltinHttpRequestWeb()
    if module == SERVICE_MONITOR_MODULE:
        return BuiltinServiceMonitorWeb()
    if module == SOUND_CARD_MODULE:
        return BuiltinSoundCardWeb()
    if module == web_widget.MODULE:
        return web_widget.WebWidgetEditor(get_db_connection, sip_query_all, sip_execute, sip_form_frame)
    if module == cap.MODULE:
        return cap_endpoint.Editor(sip_query_all, sip_execute, sip_form_frame)
    if module == save_to_file.MODULE:
        return save_to_file.Editor(sip_query_all, sip_execute, sip_form_frame)
    if not safe_module_name(module):
        if missing_ok:
            return None
        raise FileNotFoundError("invalid endpoint module")
    package = discover_endpoint_modules(extract_if_trusted=True).get(module)
    if not endpoint_module_can_load(package):
        if missing_ok:
            return None
        raise FileNotFoundError("endpoint module is not loadable")
    web_path = Path(package.get("web_path") or "") / "web.py"
    if not web_path.is_file():
        if missing_ok:
            return None
        raise FileNotFoundError("endpoint module has no web.py")
    spec = importlib.util.spec_from_file_location(f"endpoint_module_web_{module}", web_path)
    if spec is None or spec.loader is None:
        if missing_ok:
            return None
        raise FileNotFoundError("endpoint module web.py is not importable")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"endpoint_module_web_{module}"] = mod
    spec.loader.exec_module(mod)
    return mod


def endpoint_module_web_root(module):
    if module == "siptrunks":
        return None
    if module in {HTTP_REQUEST_MODULE, cap.MODULE, save_to_file.MODULE, web_widget.MODULE}:
        return None
    package = discover_endpoint_modules(extract_if_trusted=True).get(module)
    if not endpoint_module_can_load(package):
        return None
    return Path(package.get("web_path") or "")


def normalize_target_entry(target):
    if isinstance(target, (list, tuple)):
        return [str(item or "").strip() for item in target if str(item or "").strip()]
    text = str(target or "").strip()
    if not text:
        return []
    if text.startswith("[") and text.endswith("]"):
        try:
            parsed = ast.literal_eval(text)
        except Exception:
            parsed = None
        if isinstance(parsed, (list, tuple)):
            return [str(item or "").strip() for item in parsed if str(item or "").strip()]
    return [text]


def is_8k_ulaw(file_path):
    try:
        with wave.open(file_path, "rb") as wav_file:
            n_channels, sample_width, framerate, _n_frames, compression, _ = wav_file.getparams()
            return framerate == 8000 and sample_width == 1 and compression == "ULAW" and n_channels == 1
    except Exception:
        return False


def resolve_audio_file(audio_file):
    from srv.plugin_audio import is_reference, resolve_clip
    if str(audio_file or "").startswith("cap-audio/"):
        clip = cap_inbound.resolve_audio(audio_file)
        return str(clip) if clip else None

    if is_reference(audio_file):
        clip = resolve_clip(audio_file)
        return str(clip) if clip else None
    candidate = Path(audio_file)
    if candidate.is_file():
        return str(candidate)
    raw = str(audio_file or "").replace("\0", "").replace("\\", "/").split("/")[-1].strip()
    candidates = []
    if raw:
        candidates.append(raw)
        secure = re.sub(r"[^A-Za-z0-9_.-]", "_", raw).strip("._")
        if secure and secure not in candidates:
            candidates.append(secure)
    search_roots = [Path("/var/lib/openpagingserver/assets/"), BASE_DIR / "assets", BASE_DIR / "sip" / "audio"]
    for root in search_roots:
        for name in candidates:
            path = root / name
            if path.exists():
                return str(path)
        lowered = {name.lower() for name in candidates}
        try:
            for path in root.iterdir():
                if path.is_file() and path.name.lower() in lowered:
                    return str(path)
        except OSError:
            continue
    return None


def audio_frames(audio_files_str):
    for audio_file in split_audio_entries(audio_files_str):
        if not audio_file:
            continue
        silence_frames = silence_duration(audio_file, frame_ms=20)
        if silence_frames is not None:
            for _ in range(silence_frames):
                yield b"\xff" * 160
            continue
        tts_payload = decode_tts_token(audio_file)
        if tts_payload:
            yield from iter_tts_ffmpeg_chunks(
                tts_payload,
                ["-ar", str(8000), "-ac", "1", "-f", "mulaw", "-flush_packets", "1", "pipe:1"],
                chunk_size=160,
                pad_byte=b"\xff",
            )
            continue
        file_path = resolve_audio_file(audio_file)
        if not file_path:
            continue
        if is_8k_ulaw(file_path):



            with wave.open(file_path, "rb") as handle:
                while True:
                    chunk = handle.readframes(160)
                    if not chunk:
                        break
                    yield chunk.ljust(160, b"\xff")
            continue
        ffmpeg = subprocess.Popen(
            [
                "ffmpeg",
                "-v",
                "quiet",
                "-i",
                file_path,
                "-ar",
                str(8000),
                "-ac",
                "1",
                "-f",
                "mulaw",
                "-flush_packets",
                "1",
                "pipe:1",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        while True:
            chunk = ffmpeg.stdout.read(160)
            if not chunk:
                break
            yield chunk.ljust(160, b"\xff")
        ffmpeg.stdout.close()
        ffmpeg.wait()


def endpoint_pcm_audio_frames(audio_files_str, *, resolve_file=resolve_audio_file):
    """Yield source audio in the recommended high-quality internal contract."""
    for audio_file in split_audio_entries(audio_files_str):
        if not audio_file:
            continue
        silence_frames = silence_duration(audio_file, frame_ms=ENDPOINT_PCM_FRAME_MS)
        if silence_frames is not None:
            for _ in range(silence_frames):
                yield ENDPOINT_PCM_SILENCE_FRAME
            continue
        tts_payload = decode_tts_token(audio_file)
        if tts_payload:
            yield from iter_tts_ffmpeg_chunks(
                tts_payload,
                [
                    "-ar", str(ENDPOINT_PCM_SAMPLE_RATE),
                    "-ac", str(ENDPOINT_PCM_CHANNELS),
                    "-f", "s16le",
                    "-flush_packets", "1",
                    "pipe:1",
                ],
                chunk_size=ENDPOINT_PCM_FRAME_BYTES,
                pad_byte=b"\x00",
            )
            continue
        file_path = resolve_file(audio_file)
        if not file_path:
            continue
        ffmpeg = subprocess.Popen(
            [
                "ffmpeg",
                "-v",
                "quiet",
                "-i",
                file_path,
                "-ar",
                str(ENDPOINT_PCM_SAMPLE_RATE),
                "-ac",
                str(ENDPOINT_PCM_CHANNELS),
                "-f",
                "s16le",
                "-flush_packets",
                "1",
                "pipe:1",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            while chunk := ffmpeg.stdout.read(ENDPOINT_PCM_FRAME_BYTES):
                yield chunk.ljust(ENDPOINT_PCM_FRAME_BYTES, b"\x00")
        finally:
            ffmpeg.stdout.close()
            if ffmpeg.poll() is None:
                ffmpeg.terminate()
            ffmpeg.wait()


def internal_stream_audio_frames(audio_files_str, internal_codec=None):
    """Yield 20 ms frames directly in the selected internal stream format."""
    selected = configured_internal_streaming_codec() if internal_codec is None else internal_codec
    if internal_streaming_uses_pcm(selected):
        yield from endpoint_pcm_audio_frames(audio_files_str)
    else:
        yield from audio_frames(audio_files_str)


def developer_audio_frames(internal_codec):
    if not developer_mode_enabled():
        return
    try:
        voices = available_tts_voices()
    except Exception as exc:
        log(f"Developer audio voice discovery failed: {exc}")
        return
    local = [voice for voice in voices if voice.get("engine") in {"festival", "swift", "piper"}]
    local.sort(key=lambda voice: not (
        voice["engine"] == "festival" and voice["voice"] in {"kal_diphone", "kal"}
    ))
    for voice in local:
        token = encode_tts_token({
            "engine": voice["engine"],
            "voice": voice["voice"],
            "text": (
                "WARNING! Developer mode is enabled on this system. "
                "Do not use this system for production use."
            ),
        })
        with contextlib.closing(internal_stream_audio_frames(token, internal_codec)) as frames:
            try:
                first = next(frames)
            except StopIteration:
                continue
            except Exception as exc:
                log(f"Developer audio synthesis failed for {voice['voice']}: {exc}")
                continue
            yield first
            yield from frames
            return
    log("Developer audio warning could not be synthesized by an installed TTS voice")


def broadcast_audio_frames(audio_files, internal_codec):
    yield from internal_stream_audio_frames(audio_files, internal_codec)
    yield from developer_audio_frames(internal_codec)


def fetch_broadcast(broadcast_id):
    return fetch_active_broadcast(broadcast_id)


class BroadcastRecordingWriter:
    def __init__(self, broadcast_id, internal_codec):
        audio_format = internal_stream_audio_metadata(internal_codec)
        self.sample_rate = audio_format["audio_sample_rate"]
        self.uses_pcm = internal_streaming_uses_pcm(internal_codec)
        self.broadcast_id = str(broadcast_id or "").strip() or uuid.uuid4().hex
        self.runtime_dir = RUNTIME_DIR / "broadcast-recordings"
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.runtime_dir / f"broadcast-{self.broadcast_id}.wav"
        self.wave_file = wave.open(str(self.path), "wb")
        self.wave_file.setnchannels(audio_format["audio_channels"])
        self.wave_file.setsampwidth(2)
        self.wave_file.setframerate(self.sample_rate)
        self.closed = False

    def write_frame(self, frame):
        if self.closed:
            return
        payload = bytes(frame or b"")
        if not payload:
            return
        if not self.uses_pcm:
            payload = b"".join(map(ULAW_TO_PCM16LE_TABLE.__getitem__, payload))
        self.wave_file.writeframesraw(payload)

    def close(self):
        if self.closed:
            return
        try:
            self.wave_file.close()
        finally:
            self.closed = True


def apply_broadcast_recipient_policy(record, disabled=None):
    updated = dict(record or {})
    policy_enabled = all_recipients_disabled() if disabled is None else bool(disabled)
    if not policy_enabled:
        return updated, False, False

    groups, removed_group_all = apply_all_recipients_policy(
        updated.get("groups"),
        disabled=True,
    )
    changed = groups != str(updated.get("groups") or "").strip()
    updated["groups"] = groups

    explicit = updated.get("explicit_targets")
    explicit_present = isinstance(explicit, (list, tuple, set)) or bool(explicit)
    filtered_explicit = []
    if explicit_present:
        source = explicit if isinstance(explicit, (list, tuple, set)) else str(explicit).replace(",", " ").split()
        for item in source:
            token = str(item or "").strip()
            if not token or is_all_recipients_target(token):
                changed = True
                continue
            if token not in filtered_explicit:
                filtered_explicit.append(token)
        updated["explicit_targets"] = filtered_explicit

    should_drop = (explicit_present and not filtered_explicit) or (
        not explicit_present and removed_group_all and not groups
    )
    return updated, should_drop, changed


def broadcast_target_tokens(record):
    explicit = (record or {}).get("explicit_targets")
    exclude = (record or {}).get("exclude_targets")
    targets = []
    seen = set()
    if isinstance(explicit, (list, tuple, set)):
        source = explicit
    elif explicit:
        source = str(explicit).replace(",", " ").split()
    else:
        source = resolve_group_targets((record or {}).get("groups"))
    for item in source:
        token = str(item or "").strip()
        if token and token not in seen:
            seen.add(token)
            targets.append(token)
    excluded = set()
    if isinstance(exclude, (list, tuple, set)):
        excluded = {str(item or "").strip() for item in exclude if str(item or "").strip()}
    elif exclude:
        excluded = {token for token in str(exclude).replace(",", " ").split() if token}
    if not excluded:
        return targets
    return [token for token in targets if token not in excluded]


def hydrate_active_record_from_history(record):
    hydrated = dict(record or {})
    broadcast_id = str(hydrated.get("id") or "").strip()
    if not broadcast_id:
        return hydrated
    conn = pymysql.connect(
        host=DB_HOST,
        user=DB_USER,
        password=DB_PASS,
        database=DB_NAME,
        cursorclass=pymysql.cursors.DictCursor,
    )
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW COLUMNS FROM broadcasts")
            columns = {row["Field"] for row in cur.fetchall() if row.get("Field")}
            wanted = [
                "id",
                "name",
                "shortmessage",
                "longmessage",
                "public_message",
                "icon",
                "color",
                "vendor_specific",
                "font",
                "type",
                "expires",
                "issued",
                "groups",
                "image",
                "audio",
                "sender",
                "priority",
                "delivery",
                "template_id",
                "expires_rule",
            ]
            selected = [column for column in wanted if column in columns]
            if not selected:
                return hydrated
            select_sql = ", ".join(f"`{column}`" for column in selected)
            cur.execute(f"SELECT {select_sql} FROM broadcasts WHERE id=%s LIMIT 1", (broadcast_id,))
            history_row = cur.fetchone()
            if not history_row:
                return hydrated
            for key, value in history_row.items():
                if value is not None:
                    hydrated[key] = value
            return hydrated
    finally:
        conn.close()


def fetch_pending_broadcast_ids(limit=20):
    return list_pending_active_broadcast_ids(limit=limit, exclude_sender="")


def claim_broadcast_delivery(broadcast_id, stream_id):
    return claim_active_broadcast_delivery(broadcast_id, stream_id)


def mark_broadcast_history_delivery(broadcast_id, status):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE broadcasts SET delivery=%s WHERE id=%s", (status, broadcast_id))
        conn.commit()
    finally:
        conn.close()


def update_broadcast_history_groups(broadcast_id, groups):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE broadcasts SET `groups`=%s WHERE id=%s", (groups, broadcast_id))
        conn.commit()
    finally:
        conn.close()


def resolve_group_targets(group_id):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            groups_value, _removed_all = apply_all_recipients_policy(group_id, cursor=cur)
            group_ids = []
            for gid in groups_value.split("."):
                token = gid.strip()
                if token and token not in group_ids:
                    group_ids.append(token)
            if not group_ids:
                return []
            rows = fetch_group_rows(cur, None if "0" in group_ids else group_ids)
            targets = regular_group_targets(rows)
            if targets:
                return targets
            if "0" in group_ids:
                target_list = set()
                for module_name in output_module_names():
                    target_list.add(f"{module_name}/all")
                return sorted(target_list)
            return []
    finally:
        conn.close()


def enabled_module_dirs():
    discovered = discover_modules()
    states = module_enabled_states(discovered)
    return {module_name for module_name, is_enabled in states.items() if is_enabled and module_name in discovered}


def normalize_module_name(value):
    return "".join(ch for ch in str(value).lower() if ch.isalnum())


def resolve_module_name(module_name, discovered=None):
    if discovered is None:
        discovered = discover_modules()
    if module_name in SIP_MODULES or module_name in discovered:
        return module_name
    wanted = normalize_module_name(module_name)
    for candidate in discovered:
        normalized = normalize_module_name(candidate)
        if normalized == wanted or wanted.startswith(normalized) or normalized.startswith(wanted):
            return candidate
    return module_name


def module_info_type(module_name):
    if module_name in {"dialplan", night_ringer.MODULE}:
        return "Input"
    if module_name in {"siptrunks", *DEVICE_MODULES}:
        return "Input+Output"
    if module_name in {MULTICAST_RTP_MODULE, cap.MODULE}:
        return "Input+Output"
    if module_name in {HTTP_REQUEST_MODULE, save_to_file.MODULE, web_widget.MODULE, freepbx.MODULE}:
        return "Output"
    if module_name == SERVICE_MONITOR_MODULE:
        return "Input"
    if module_name == SOUND_CARD_MODULE:
        return "Input+Output"
    package = discover_endpoint_modules(extract_if_trusted=False).get(module_name)
    if endpoint_module_can_load(package):
        manifest = package.get("manifest") or {}
        try:
            return normalize_module_type(manifest.get("input_type") or manifest.get("type"))
        except ValueError as exc:
            log(f"manifest module type error in {module_name}: {exc}")
            return ""
    discovered = discover_modules()
    entry = discovered.get(module_name)
    if entry is None:
        return ""
    info = module_info_from_entry(module_name, entry)
    return str(info.get("input_type") or "")


def module_is_input_capable(module_name):
    return module_type_has_input(module_info_type(module_name))


def endpoint_is_output_capable(endpoint):
    if not isinstance(endpoint, dict):
        return False
    if endpoint.get("output_capable") is False:
        return False
    direction = str(endpoint.get("direction") or endpoint.get("input_type") or "").lower()
    if "output" in direction:
        return True
    capabilities = endpoint.get("capabilities")
    if isinstance(capabilities, list):
        lowered = {str(item).strip().lower() for item in capabilities}
        if "output" in lowered or "bells" in lowered:
            return True
    return bool(endpoint.get("bell_capable"))


def module_is_output_capable(module_name, mod=None):
    module_type = module_info_type(module_name).lower()
    return module_type_has_output(module_type)


def output_module_names():
    with loaded_modules_lock:
        modules_snapshot = list(loaded_modules.items())
    names = []
    device_outputs = None
    for module_name, mod in modules_snapshot:
        if module_name == freepbx.MODULE and not freepbx.inventory and not freepbx_destination_rows():
            continue
        if module_name in DEVICE_MODULES:
            if device_outputs is None:
                device_outputs = {DEVICE_MODULE[row["device_kind"]] for row in speakers() if broadcast_device(row)}
            if module_name not in device_outputs:
                continue
        if module_name == MULTICAST_RTP_MODULE and multicast_rtp_endpoint_count() <= 0:
            continue
        if module_name == HTTP_REQUEST_MODULE and http_request_endpoint_count() <= 0:
            continue
        if module_name == SOUND_CARD_MODULE and sound_card_endpoint_count() <= 0:
            continue
        if module_name in {cap.MODULE, save_to_file.MODULE, web_widget.MODULE}:
            try:
                if mod.count() <= 0:
                    continue
            except Exception as exc:
                log(f"{module_name} endpoint count error: {exc}")
                continue
        if module_is_output_capable(module_name, mod):
            names.append(module_name)
    return names


def discover_modules():
    discovered = {}
    for module_name, package in discover_endpoint_modules(extract_if_trusted=True).items():
        if not endpoint_module_can_load(package):
            continue
        entry = Path(package["payload_path"]) / "index.py"
        if entry.is_file():
            discovered[module_name] = entry
    return discovered


def endpoint_module_registry_columns(cur):
    cur.execute("SHOW COLUMNS FROM endpointmodulesloaded")
    return {row[0].lower() for row in cur.fetchall()}


def ensure_module_registry_table():
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "CREATE TABLE IF NOT EXISTS endpointmodulesloaded ("
                "`dir` VARCHAR(100) NOT NULL, "
                "enabled VARCHAR(10) NOT NULL DEFAULT 'true', "
                "`tables` TEXT DEFAULT NULL, "
                "package_path TEXT DEFAULT NULL, "
                "trusted VARCHAR(10) NOT NULL DEFAULT 'false', "
                "signature_state VARCHAR(32) NOT NULL DEFAULT 'unsigned', "
                "signer VARCHAR(255) DEFAULT NULL, "
                "load_error TEXT DEFAULT NULL, "
                "manifest_json LONGTEXT DEFAULT NULL, "
                "PRIMARY KEY (`dir`)"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci"
            )
            columns = endpoint_module_registry_columns(cur)
            additions = {
                "tables": "`tables` TEXT DEFAULT NULL",
                "package_path": "package_path TEXT DEFAULT NULL",
                "trusted": "trusted VARCHAR(10) NOT NULL DEFAULT 'false'",
                "signature_state": "signature_state VARCHAR(32) NOT NULL DEFAULT 'unsigned'",
                "signer": "signer VARCHAR(255) DEFAULT NULL",
                "load_error": "load_error TEXT DEFAULT NULL",
                "manifest_json": "manifest_json LONGTEXT DEFAULT NULL",
            }
            for column, sql in additions.items():
                if column not in columns:
                    try:
                        cur.execute(f"ALTER TABLE endpointmodulesloaded ADD COLUMN {sql}")
                    except pymysql.err.OperationalError as exc:
                        if not exc.args or exc.args[0] != pymysql.constants.ER.DUP_FIELDNAME:
                            raise
        conn.commit()
    finally:
        conn.close()


def upsert_module_package_registry(packages=None):
    packages = packages or discover_endpoint_modules(extract_if_trusted=False)
    ensure_module_registry_table()
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            for module_name, package in packages.items():
                manifest = package.get("manifest") or {}
                verification = package.get("verification") or {}
                cur.execute("SELECT enabled, `tables` FROM endpointmodulesloaded WHERE `dir`=%s", (module_name,))
                existing = cur.fetchone()
                enabled = existing[0] if existing else ("true" if endpoint_module_can_load(package) else "false")
                tables = existing[1] if existing else ""
                cur.execute(
                    "INSERT INTO endpointmodulesloaded "
                    "(`dir`, enabled, `tables`, package_path, trusted, signature_state, signer, load_error, manifest_json) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                    "ON DUPLICATE KEY UPDATE "
                    "package_path=VALUES(package_path), trusted=VALUES(trusted), "
                    "signature_state=VALUES(signature_state), signer=VALUES(signer), "
                    "load_error=VALUES(load_error), manifest_json=VALUES(manifest_json)",
                    (
                        module_name,
                        enabled,
                        tables,
                        str(package.get("bundle_path") or ""),
                        "true" if package.get("trusted") else "false",
                        verification.get("signature_state") or "unsigned",
                        verification.get("organization") or "",
                        package.get("load_error") or "",
                        json.dumps(manifest, sort_keys=True),
                    ),
                )
        conn.commit()
    finally:
        conn.close()


def module_enabled_states(discovered=None):
    if discovered is None:
        discovered = discover_modules()
    upsert_module_package_registry()
    ensure_module_registry_table()
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT `dir`, enabled FROM endpointmodulesloaded")
            rows = cur.fetchall()
    finally:
        conn.close()
    states = {}
    for row in rows:
        module_name = resolve_module_name(row[0], discovered)
        if module_name:
            states[module_name] = str(row[1] or "").strip().lower() == "true"
    if not rows:
        for module_name in discovered:
            states[module_name] = True
    else:
        for module_name in discovered:
            states.setdefault(module_name, False)
    return states


def make_thirdparty_preexec(record, original_preexec=None):
    def preexec():
        os.initgroups(record.pw_name, record.pw_gid)
        os.setgid(record.pw_gid)
        os.setuid(record.pw_uid)
        if original_preexec is not None:
            original_preexec()

    return preexec


def prepare_thirdparty_popen_kwargs(kwargs, record):
    prepared = dict(kwargs)
    original_preexec = prepared.get("preexec_fn")
    prepared["preexec_fn"] = make_thirdparty_preexec(record, original_preexec)
    env = prepared.get("env")
    prepared_env = dict(os.environ if env is None else env)
    prepared_env.setdefault("USER", record.pw_name)
    prepared_env.setdefault("LOGNAME", record.pw_name)
    if getattr(record, "pw_dir", None):
        prepared_env.setdefault("HOME", record.pw_dir)
    prepared["env"] = prepared_env
    return prepared


def endpoint_module_popen(module_name, args, **kwargs):
    record = resolve_thirdparty_user_record(f"endpoint module {module_name}")
    if record is None:
        return subprocess.Popen(args, **kwargs)
    try:
        return subprocess.Popen(args, **prepare_thirdparty_popen_kwargs(kwargs, record))
    except Exception as exc:
        log_thirdparty_warning(
            f"thirdparty-popen-{module_name}-{record.pw_name}",
            f"Unable to start endpoint module process for {module_name} as THIRDPARTY_USER={record.pw_name!r}: {exc}; using the main OPS user",
        )
        return subprocess.Popen(args, **kwargs)


def endpoint_module_run(module_name, args, **kwargs):
    record = resolve_thirdparty_user_record(f"endpoint module {module_name}")
    if record is None:
        return subprocess.run(args, **kwargs)
    try:
        return subprocess.run(args, **prepare_thirdparty_popen_kwargs(kwargs, record))
    except Exception as exc:
        log_thirdparty_warning(
            f"thirdparty-run-{module_name}-{record.pw_name}",
            f"Unable to run endpoint module process for {module_name} as THIRDPARTY_USER={record.pw_name!r}: {exc}; using the main OPS user",
        )
        return subprocess.run(args, **kwargs)


class EndpointModuleCoreProxy:
    def __init__(self, module_name, parent_core):
        self.module_name = module_name
        self.parent_core = parent_core

    def log(self, msg):
        module_log(self.module_name, msg)
        if self.parent_core is not None and hasattr(self.parent_core, "log"):
            self.parent_core.log(f"[endpoint:{self.module_name}] {msg}")

    def request_table(self, logical_name, create_sql=None):
        return request_module_table(self.module_name, logical_name, create_sql)

    def system_info(self, key):
        return endpoint_system_info(key)

    def thirdparty_user(self):
        return configured_thirdparty_user()

    def popen(self, args, **kwargs):
        return endpoint_module_popen(self.module_name, args, **kwargs)

    def run(self, args, **kwargs):
        return endpoint_module_run(self.module_name, args, **kwargs)

    def forward_multicast_packet(self, address, port, payload, family=None, ttl=None):
        return forward_multicast_packet(payload, address, port, family=family, ttl=ttl)

    def send_message(self, message_id, group_id, sender_id=None, sender=None, priority=None, vendor_specific=None):
        return input_module_send_message(
            self.module_name,
            message_id,
            group_id,
            sender_id=sender_id,
            sender=sender,
            priority=priority,
            vendor_specific=vendor_specific,
        )

    def send_custom_message(self, group_id, **values):
        return input_module_send_custom_message(self.module_name, group_id, values)


def module_log(module_name, msg):
    if not DEBUG:
        return
    safe_name = package_module_name(module_name)
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
    try:
        target = MODULE_LOG_DIR / safe_name / "module.log"
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        pass


def module_owned_tables(module_name):
    ensure_module_registry_table()
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT `tables` FROM endpointmodulesloaded WHERE `dir`=%s", (module_name,))
            row = cur.fetchone()
    finally:
        conn.close()
    if not row or not row[0]:
        return []
    return [item.strip() for item in str(row[0]).split(",") if item.strip()]


def set_module_owned_tables(module_name, tables):
    clean_tables = []
    for table in tables:
        table = str(table or "").strip()
        if table.startswith("endpoints-") and table not in clean_tables:
            clean_tables.append(table)
    ensure_module_registry_table()
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE endpointmodulesloaded SET `tables`=%s WHERE `dir`=%s",
                (",".join(clean_tables), module_name),
            )
        conn.commit()
    finally:
        conn.close()


def request_module_table(module_name, logical_name, create_sql=None):
    logical = re.sub(r"[^A-Za-z0-9_-]+", "-", str(logical_name or "").strip()).strip("-")
    if not logical:
        raise ValueError("table name is required")
    real_table = logical if logical.startswith("endpoints-") else f"endpoints-{logical}"
    owned = module_owned_tables(module_name)
    if real_table not in owned:
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT `dir` FROM endpointmodulesloaded WHERE FIND_IN_SET(%s, `tables`) AND `dir`<>%s LIMIT 1",
                    (real_table, module_name),
                )
                if cur.fetchone():
                    raise ValueError(f"table {logical} is already owned by another module")
            if create_sql:
                with conn.cursor() as cur:
                    cur.execute(str(create_sql).replace(f"`{logical}`", f"`{real_table}`"))
            conn.commit()
        finally:
            conn.close()
        owned.append(real_table)
        set_module_owned_tables(module_name, owned)
    return logical


def endpoint_system_info(key):
    key = str(key or "").strip().lower()
    allowed_settings = {
        "product_name": "productname",
        "productname": "productname",
        "site_name": "sitename",
        "sitename": "sitename",
    }
    parameter = allowed_settings.get(key)
    if not parameter:
        return ""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM systemsettings WHERE parameter=%s LIMIT 1", (parameter,))
            row = cur.fetchone()
            return row[0] if row else ""
    finally:
        conn.close()


def ensure_message_vendor_schema():
    global message_vendor_schema_ready
    if message_vendor_schema_ready:
        return
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW COLUMNS FROM messages")
            message_columns = {row[0] for row in cur.fetchall()}
            if "vendor_specific" not in message_columns:
                cur.execute("ALTER TABLE messages ADD COLUMN vendor_specific TEXT DEFAULT NULL")
            if "font" not in message_columns:
                cur.execute("ALTER TABLE messages ADD COLUMN font VARCHAR(255) DEFAULT NULL")
            cur.execute("SHOW COLUMNS FROM messages LIKE 'image'")
            messages_image = cur.fetchone()
            if messages_image is None:
                cur.execute("ALTER TABLE messages ADD COLUMN image TEXT DEFAULT NULL")
            elif "text" not in str(messages_image[1] or "").lower():
                cur.execute("ALTER TABLE messages MODIFY COLUMN image TEXT DEFAULT NULL")
            cur.execute("SHOW COLUMNS FROM messages LIKE 'audio'")
            message_audio = cur.fetchone()
            if message_audio and "text" not in str(message_audio[1] or "").lower():
                cur.execute("ALTER TABLE messages MODIFY COLUMN audio TEXT DEFAULT NULL")
            cur.execute("SHOW COLUMNS FROM broadcasts")
            broadcast_columns = {row[0] for row in cur.fetchall()}
            if "vendor_specific" not in broadcast_columns:
                cur.execute("ALTER TABLE broadcasts ADD COLUMN vendor_specific TEXT DEFAULT NULL")
            else:
                cur.execute("ALTER TABLE broadcasts MODIFY COLUMN vendor_specific TEXT DEFAULT NULL")
            if "font" not in broadcast_columns:
                cur.execute("ALTER TABLE broadcasts ADD COLUMN font VARCHAR(255) DEFAULT NULL")
            cur.execute("SHOW COLUMNS FROM broadcasts LIKE 'image'")
            broadcasts_image = cur.fetchone()
            if broadcasts_image is None:
                cur.execute("ALTER TABLE broadcasts ADD COLUMN image TEXT DEFAULT NULL")
            elif "text" not in str(broadcasts_image[1] or "").lower():
                cur.execute("ALTER TABLE broadcasts MODIFY COLUMN image TEXT DEFAULT NULL")
            cur.execute("SHOW COLUMNS FROM broadcasts LIKE 'audio'")
            broadcast_audio = cur.fetchone()
            if broadcast_audio and "text" not in str(broadcast_audio[1] or "").lower():
                cur.execute("ALTER TABLE broadcasts MODIFY COLUMN audio TEXT DEFAULT NULL")
        conn.commit()
        message_vendor_schema_ready = True
    finally:
        conn.close()


def clean_group_value(value):
    raw = value if isinstance(value, (list, tuple, set)) else str(value or "").replace(",", ".").split(".")
    parts = []
    for item in raw:
        for part in str(item or "").replace(",", ".").split("."):
            part = part.strip()
            if part and part not in parts:
                parts.append(part)
    return ".".join(parts)


def validate_group_value(cursor, value):
    groups = clean_group_value(value)
    groups, _removed_all = apply_all_recipients_policy(groups, cursor=cursor)
    if not groups:
        raise ValueError("group_id is required")
    if groups == "0":
        return groups
    for group_id in groups.split("."):
        cursor.execute("SELECT 1 FROM `groups` WHERE id=%s LIMIT 1", (group_id,))
        if cursor.fetchone() is None:
            raise ValueError(f"group {group_id} was not found")
    return groups


def resolve_sender_value(cursor, sender_id=None, sender=None):
    sender = str(sender or "").strip()
    if sender:
        return sender[:100]
    sender_id = str(sender_id or "").strip()
    if sender_id:
        cursor.execute("SELECT username FROM users WHERE id=%s LIMIT 1", (sender_id,))
        row = cursor.fetchone()
        if row is None:
            raise ValueError("sender user was not found")
        if isinstance(row, dict):
            return str(row.get("username") or f"user:{sender_id}")[:100]
        return str(row[0] or f"user:{sender_id}")[:100]
    return "Endpoint Module"


def validate_message_priority(priority):
    if priority in (None, ""):
        return None
    priority = str(priority).strip()
    if priority not in VALID_MESSAGE_PRIORITIES:
        raise ValueError("priority must be Low, Normal, High, or Emergency")
    return priority


def vendor_specific_for_module(module_name, value):
    if value in (None, ""):
        return None
    from broadcasts import parse_vendor_specific, serialize_vendor_specific

    if isinstance(value, dict):
        parsed = parse_vendor_specific(value)
        if module_name in parsed:
            return serialize_vendor_specific(parsed)
    else:
        parsed = parse_vendor_specific(value)
        if parsed and module_name in parsed:
            return serialize_vendor_specific(parsed)
    return serialize_vendor_specific({module_name: value})


def ensure_module_can_send(module_name):
    if not module_is_input_capable(module_name):
        raise PermissionError("module type must be Input or Input+Output to send messages")


def int_env(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def input_rate_limit_exceeded(scope, key, limit, window_seconds):
    if limit <= 0 or window_seconds <= 0:
        return False, 0
    now = time.monotonic()
    bucket_key = (scope, str(key or "unknown"))
    with input_rate_limit_lock:
        bucket = input_rate_limit_buckets.setdefault(bucket_key, deque())
        cutoff = now - window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            retry_after = max(1, int(window_seconds - (now - bucket[0])))
            return True, retry_after
        bucket.append(now)
    return False, 0


def enforce_input_module_send_rate_limit(module_name):
    if str(os.getenv("OPS_INPUT_MODULE_RATE_LIMIT_ENABLE", "1")).strip().lower() in {"0", "false", "no", "off"}:
        return
    clean_module = str(module_name or "unknown").strip() or "unknown"
    checks = [
        (
            "input-module-send-minute",
            clean_module,
            int_env("OPS_INPUT_MODULE_SEND_RATE_LIMIT_PER_MINUTE", 30),
            60,
        ),
        (
            "input-module-send-hour",
            clean_module,
            int_env("OPS_INPUT_MODULE_SEND_RATE_LIMIT_PER_HOUR", 300),
            3600,
        ),
        (
            "input-module-send-global-minute",
            "all",
            int_env("OPS_INPUT_MODULE_GLOBAL_SEND_RATE_LIMIT_PER_MINUTE", 180),
            60,
        ),
    ]
    for scope, key, limit, window_seconds in checks:
        limited, retry_after = input_rate_limit_exceeded(scope, key, limit, window_seconds)
        if limited:
            raise RateLimitExceeded(retry_after)


def input_module_send_message(module_name, message_id, group_id, sender_id=None, sender=None, priority=None, vendor_specific=None):
    ensure_module_can_send(module_name)
    enforce_input_module_send_rate_limit(module_name)
    ensure_message_vendor_schema()
    from broadcasts import (
        create_broadcast_from_template,
        expire_any_message_rule_broadcasts,
        expire_broadcasts_triggered_by_template,
        expire_message_rule_broadcasts,
        fetch_template,
    )

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            groups = validate_group_value(cur, group_id)
            sender_value = resolve_sender_value(cur, sender_id=sender_id, sender=sender)
            template = fetch_template(cur, message_id)
            if not template:
                raise ValueError("message was not found")
            overrides = {"source_module": module_name}
            priority_value = validate_message_priority(priority)
            if priority_value:
                overrides["priority"] = priority_value
            vendor_value = vendor_specific_for_module(module_name, vendor_specific)
            if vendor_value is not None:
                overrides["vendor_specific"] = vendor_value
            broadcast_id, expires_rule = create_broadcast_from_template(
                cur,
                template,
                groups,
                sender_value,
                overrides=overrides or None,
            )
            trigger_priority = (overrides or {}).get("priority") or template.get("priority")
            if str(trigger_priority or "").strip().lower() != "emergency":
                expire_message_rule_broadcasts(
                    cur,
                    expires_rule,
                    [broadcast_id],
                    trigger_groups=groups,
                )
                expire_broadcasts_triggered_by_template(
                    cur,
                    message_id,
                    [broadcast_id],
                    trigger_groups=groups,
                )
        conn.commit()
        return broadcast_id
    finally:
        conn.close()


def input_module_send_custom_message(module_name, group_id, values):
    ensure_module_can_send(module_name)
    enforce_input_module_send_rate_limit(module_name)
    ensure_message_vendor_schema()
    from broadcasts import create_custom_broadcast, expire_any_message_rule_broadcasts, expire_message_rule_broadcasts

    values = {**(values or {}), "source_module": module_name}
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            groups = validate_group_value(cur, group_id)
            sender_value = resolve_sender_value(
                cur,
                sender_id=values.pop("sender_id", None) or values.pop("user_id", None),
                sender=values.pop("sender", None),
            )
            priority_value = validate_message_priority(values.get("priority") or "Normal")
            values["priority"] = priority_value or "Normal"
            values["name"] = values.get("name") or "Custom message"
            if "vendor_specific" in values:
                values["vendor_specific"] = vendor_specific_for_module(module_name, values.get("vendor_specific")) or ""
            elif "vendor_parameters" in values:
                values["vendor_specific"] = vendor_specific_for_module(module_name, values.pop("vendor_parameters")) or ""
            broadcast_id, expires_rule = create_custom_broadcast(cur, values, groups=groups, sender=sender_value)
            trigger_priority = values.get("priority")
            if str(trigger_priority or "").strip().lower() != "emergency":
                expire_message_rule_broadcasts(
                    cur,
                    expires_rule,
                    [broadcast_id],
                    trigger_groups=groups,
                )
                expire_any_message_rule_broadcasts(
                    cur,
                    [broadcast_id],
                    trigger_groups=groups,
                )
        conn.commit()
        return broadcast_id
    finally:
        conn.close()


def apply_module_install_sql(module_name, entry):
    install_sql = Path(entry).parent / "install.sql"
    if not install_sql.is_file():
        return
    sql = install_sql.read_text(encoding="utf-8", errors="ignore")
    tables = module_tables_from_install_sql(sql)
    if tables:
        owned = module_owned_tables(module_name)
        for table in tables:
            if table not in owned:
                owned.append(table)
        set_module_owned_tables(module_name, owned)


def load_module(module_dir, entry):
    spec_name = f"endpoint_module_{module_dir.replace('-', '_')}"
    spec = importlib.util.spec_from_file_location(spec_name, entry)
    if spec is None or spec.loader is None:
        return
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec_name] = mod
    apply_module_install_sql(module_dir, entry)
    spec.loader.exec_module(mod)
    if hasattr(mod, "init"):
        mod.init(EndpointModuleCoreProxy(module_dir, core))
    with loaded_modules_lock:
        loaded_modules[module_dir] = mod
        module_load_errors.pop(module_dir, None)
    with module_status_lock:
        module_status_cache.pop(module_dir, None)
        module_status_tasks.pop(module_dir, None)
    log(f"load_module {module_dir}")


def mark_module_load_error(module_dir, exc):
    with loaded_modules_lock:
        module_load_errors[module_dir] = str(exc)
    with module_status_lock:
        module_status_cache.pop(module_dir, None)
        module_status_tasks.pop(module_dir, None)
    log(f"load_module error {module_dir}: {exc}")


def unload_module(module_dir):
    with loaded_modules_lock:
        mod = loaded_modules.get(module_dir)
    if mod is None:
        return
    if hasattr(mod, "shutdown"):
        mod.shutdown()
    with loaded_modules_lock:
        loaded_modules.pop(module_dir, None)
        module_load_errors.pop(module_dir, None)
    with module_status_lock:
        module_status_cache.pop(module_dir, None)
        module_status_tasks.pop(module_dir, None)
    log(f"unload_module {module_dir}")


def sync_modules():
    ensure_builtin_modules_loaded()
    enabled = enabled_module_dirs()
    discovered = discover_modules()
    log(f"sync_modules enabled={sorted(enabled)} discovered={sorted(discovered)}")
    for module_dir in enabled:
        with loaded_modules_lock:
            loaded = loaded_modules.get(module_dir)
        if module_dir in discovered and loaded is not None:
            if getattr(loaded, "__file__", None) != str(discovered[module_dir]):
                try:
                    unload_module(module_dir)
                except Exception as exc:
                    log(f"unload_module error {module_dir}: {exc}")
                    continue
                loaded = None
        if loaded is None and module_dir in discovered:
            try:
                load_module(module_dir, discovered[module_dir])
            except Exception as exc:
                mark_module_load_error(module_dir, exc)
                continue
    with loaded_modules_lock:
        loaded_names = list(loaded_modules.keys())
    for module_dir in loaded_names:
        if module_dir in BUILTIN_ENDPOINT_MODULES:
            continue
        if module_dir not in enabled:
            try:
                unload_module(module_dir)
            except Exception as exc:
                log(f"unload_module error {module_dir}: {exc}")


def schedule_module_sync(*, package_changed=False):
    """Synchronize third-party modules without blocking IPC."""
    global module_sync_thread, module_sync_pending
    with module_sync_task_lock:
        if module_sync_thread is not None:
            module_sync_pending |= package_changed
            return module_sync_thread

        def worker():
            global module_sync_thread, module_sync_pending
            while True:
                try:
                    sync_modules()
                except Exception as exc:
                    log(f"background sync_modules error: {exc}")
                with module_sync_task_lock:
                    if not module_sync_pending:
                        module_sync_thread = None
                        return
                    module_sync_pending = False

        module_sync_thread = threading.Thread(target=worker, name="endpoint-module-sync", daemon=True)
        module_sync_thread.start()
        return module_sync_thread


def shutdown_all():
    global server_socket, cap_feed_poller
    broadcast_watcher_stop.set()
    if cap_feed_poller is not None:
        cap_feed_poller.shutdown()
        cap_feed_poller = None
    close_multicast_gateway_source()
    for module_dir in list(loaded_modules.keys()):
        unload_module(module_dir)
    if server_socket is not None:
        try:
            server_socket.close()
        except OSError:
            pass
        server_socket = None
    if supports_unix_sockets():
        try:
            if ENDPOINT_IPC_SOCKET_PATH.exists() or ENDPOINT_IPC_SOCKET_PATH.is_socket():
                ENDPOINT_IPC_SOCKET_PATH.unlink()
        except OSError:
            pass


def is_all_recipients_target(target):
    token = str(target or "").strip().lower()
    if not token:
        return False
    endpoint_id = token.split("/", 1)[1].strip() if "/" in token else token
    return endpoint_id in {"0", "all"}


def normalize_targets(targets):
    target_map = {}
    block_all_recipients = all_recipients_disabled()
    with loaded_modules_lock:
        module_names = list(loaded_modules.keys())
    discovered = discover_modules()
    page_debug(
        f"normalize_targets_start raw={targets} loaded={module_names} discovered={sorted(discovered.keys())}"
    )
    for raw_target in targets:
        for target in normalize_target_entry(raw_target):
            target = target.strip()
            if not target:
                continue
            if block_all_recipients and is_all_recipients_target(target):
                log(f"normalize_targets ignored all-recipients target={target!r}")
                continue
            if "/" in target:
                module_name, sub_target = target.split("/", 1)
                module_name = resolve_module_name(module_name, discovered)
                if module_name in loaded_modules and module_is_output_capable(module_name):
                    target_map.setdefault(module_name, [])
                    if sub_target not in target_map[module_name]:
                        target_map[module_name].append(sub_target)
                continue
            for module_name in output_module_names():
                target_map.setdefault(module_name, [])
                if target not in target_map[module_name]:
                    target_map[module_name].append(target)
    log(f"normalize_targets raw={targets} mapped={target_map}")
    page_debug(f"normalize_targets_done raw={targets} mapped={target_map}")
    return target_map


def dispatch_to_module(module_name, action, stream_id, msg_id, sub_targets, metadata=None):
    with loaded_modules_lock:
        mod = loaded_modules.get(module_name)
    if mod is None:
        log(f"dispatch_to_module missing module={module_name} action={action} stream={stream_id} msg={msg_id} targets={sub_targets}")
        page_debug(f"dispatch_to_module_missing module={module_name} action={action} stream={stream_id} msg={msg_id} targets={sub_targets}")
        mark_failed(module_name, stream_id)
        return
    try:
        log(f"dispatch_to_module start module={module_name} action={action} stream={stream_id} msg={msg_id} targets={sub_targets}")
        page_debug(f"dispatch_to_module_start module={module_name} action={action} stream={stream_id} msg={msg_id} targets={sub_targets}")
        if hasattr(mod, "handle_dispatch"):
            mod.handle_dispatch(action, stream_id, msg_id, list(sub_targets), metadata)
        elif hasattr(mod, "api_endpoint"):
            for sub_target in sub_targets:
                mod.api_endpoint(f"{action} {sub_target} {stream_id} {msg_id}")
        else:
            mark_ready(module_name, stream_id)
        log(f"dispatch_to_module done module={module_name} action={action} stream={stream_id}")
        page_debug(f"dispatch_to_module_done module={module_name} action={action} stream={stream_id}")
    except Exception as exc:
        log(f"dispatch error in {module_name}: {exc}")
        page_debug(f"dispatch_to_module_error module={module_name} action={action} stream={stream_id} error={exc.__class__.__name__}: {exc}")
        mark_failed(module_name, stream_id)


def dispatch(action, stream_id, msg_id, targets, metadata=None, *, public_message=None):
    target_map = normalize_targets(targets)
    if (metadata or {}).get("runtime_kind") == night_ringer.RUNTIME_KIND:
        target_map.pop(web_widget.MODULE, None)
    if not target_map:
        log(f"dispatch no_targets action={action} stream={stream_id} msg={msg_id}")
        page_debug(f"dispatch_no_targets action={action} stream={stream_id} msg={msg_id} targets={targets}")
        return {}
    log(f"dispatch action={action} stream={stream_id} msg={msg_id} target_map={target_map}")
    page_debug(f"dispatch_start action={action} stream={stream_id} msg={msg_id} target_map={target_map}")
    for module_name, sub_targets in target_map.items():
        module_metadata = metadata
        if module_name in {cap.MODULE, save_to_file.MODULE, web_widget.MODULE, "siptrunks", *DEVICE_MODULES} and public_message:
            module_metadata = {**(metadata or {}), "public_message": public_message}
        threading.Thread(
            target=dispatch_to_module,
            args=(module_name, action, stream_id, msg_id, tuple(sub_targets), module_metadata),
            daemon=True,
        ).start()
    return target_map


def create_stream_state(stream_id, target_map):
    state = StreamState(stream_id, target_map)
    if not state.pending_modules:
        state.ready_event.set()
    with stream_states_lock:
        stream_states[stream_id] = state
    log(f"create_stream_state stream={stream_id} pending={sorted(state.pending_modules)}")
    page_debug(f"create_stream_state stream={stream_id} pending={sorted(state.pending_modules)} target_map={target_map}")
    return state


def pop_stream_state(stream_id):
    with stream_states_lock:
        state = stream_states.pop(stream_id, None)
    log(f"pop_stream_state stream={stream_id} found={state is not None}")
    return state


def mark_ready(module_name, stream_id):
    with stream_states_lock:
        state = stream_states.get(stream_id)
    if state is None:
        log(f"mark_ready missing_state module={module_name} stream={stream_id}")
        page_debug(f"mark_ready_missing_state module={module_name} stream={stream_id}")
        return
    state.mark_ready(module_name)
    log(f"mark_ready module={module_name} stream={stream_id} ready={sorted(state.ready_modules)} pending={sorted(state.pending_modules)}")
    page_debug(f"mark_ready module={module_name} stream={stream_id} ready={sorted(state.ready_modules)} pending={sorted(state.pending_modules)}")


def mark_failed(module_name, stream_id):
    with stream_states_lock:
        state = stream_states.get(stream_id)
    if state is None:
        log(f"mark_failed missing_state module={module_name} stream={stream_id}")
        page_debug(f"mark_failed_missing_state module={module_name} stream={stream_id}")
        return
    state.mark_failed(module_name)
    log(f"mark_failed module={module_name} stream={stream_id} failed={sorted(state.failed_modules)} ready={sorted(state.ready_modules)} pending={sorted(state.pending_modules)}")
    page_debug(f"mark_failed module={module_name} stream={stream_id} failed={sorted(state.failed_modules)} ready={sorted(state.ready_modules)} pending={sorted(state.pending_modules)}")


def finish_stream(stream_id, stopped=False):
    with stream_states_lock:
        state = stream_states.get(stream_id)
        if state is not None:
            state.ending = True
    with loaded_modules_lock:
        modules_snapshot = list(loaded_modules.items())
    log(f"finish_stream stream={stream_id} modules={[name for name, _ in modules_snapshot]}")
    page_debug(f"finish_stream stream={stream_id} modules={[name for name, _ in modules_snapshot]}")
    for module_name, mod in modules_snapshot:
        if hasattr(mod, "end_stream"):
            try:
                if stopped and isinstance(mod, BuiltinSipTrunksRuntime):
                    mod.end_stream(stream_id, stopped=True)
                else:
                    mod.end_stream(stream_id)
            except Exception as exc:
                log(f"end_stream error in {module_name}: {exc}")
    pop_stream_state(stream_id)


def recv_line(conn, limit=65536):
    data = bytearray()
    while len(data) < limit:
        try:
            peeked = conn.recv(4096, socket.MSG_PEEK)
        except OSError:
            break
        if not peeked:
            break
        newline_index = peeked.find(b"\n")
        take = newline_index + 1 if newline_index != -1 else len(peeked)
        chunk = conn.recv(take)
        if not chunk:
            break
        data.extend(chunk)
        if b"\n" in data:
            break
    line, _, _ = bytes(data).partition(b"\n")
    return line


def send_ipc_json(conn, payload):
    conn.sendall(json.dumps(payload, default=str).encode("utf-8") + b"\n")


def decode_ipc_json_token(token):
    raw = base64.b64decode(str(token or "").encode("ascii"), validate=True)
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        raise ValueError("IPC payload is empty")
    return json.loads(text)


def plugin_sound_request(command):
    from srv.plugin_sound import MAX_FRAMES

    if not sound_system_is_enabled() or sound_card_runtime is None:
        raise ValueError("The built-in sound card system is disabled.")
    operation = command.get("op")
    if operation == "sound.list":
        return [{"id": str(row["id"]), "name": row["device_name"], "direction": row.get("direction") or "output"}
                for row in sound_card_rows()]
    if operation not in {"sound.record", "sound.play"}:
        raise ValueError("Unknown sound card operation.")
    endpoint_id = command.get("id")
    if not isinstance(endpoint_id, str) or not re.fullmatch(r"[0-9]{1,10}", endpoint_id):
        raise ValueError("Select a configured sound card endpoint ID.")
    row = sound_card_row(endpoint_id)
    direction = "input" if operation == "sound.record" else "output"
    if not row or (row.get("direction") or "output") != direction:
        raise ValueError(f"Select a configured sound card {direction}.")
    if operation == "sound.play":
        encoded = command.get("base64")
        if not isinstance(encoded, str):
            raise ValueError("Sound card audio must be base64 PCM.")
        pcm = base64.b64decode(encoded, validate=True)
        frames, partial = divmod(len(pcm), ENDPOINT_PCM_FRAME_BYTES)
        if partial or not 1 <= frames <= MAX_FRAMES:
            raise ValueError(f"Provide between 1 and {MAX_FRAMES} complete PCM frames.")
        channel = sound_card_runtime.ensure_output_channel(row)
        if channel is None:
            raise ValueError("The sound card output is unavailable.")
        channel.queue_plugin_audio(pcm)
        return {"frames": frames}

    frames = command.get("frames")
    if type(frames) is not int or not 1 <= frames <= MAX_FRAMES:
        raise ValueError(f"Record between 1 and {MAX_FRAMES} PCM frames.")
    capture = sound_card_input_capture_acquire(sound_card_input_config(row).get("device_id"))
    try:
        with sound_card_input_frame_lock:
            sequence = sound_card_input_frames.get(capture.frame_key, {}).get("sequence", 0)
        deadline = time.monotonic() + 2
        pcm = bytearray()
        for _ in range(frames):
            sequence, frame, _timestamp = capture.read_frame(sequence, timeout=max(0, deadline - time.monotonic()))
            if frame is None:
                raise ValueError("The sound card input did not deliver audio in time.")
            pcm.extend(frame)
        return {"base64": base64.b64encode(pcm).decode("ascii"), "frames": frames}
    finally:
        sound_card_input_capture_release(capture)


def start_ipc_server():
    global server_socket
    server_socket, endpoint = create_endpoint_ipc_server_socket()
    server_socket.listen()
    log(f"ipc_server listening endpoint={endpoint}")
    while True:
        try:
            conn, _ = server_socket.accept()
        except OSError:
            break
        tune_ipc_stream_socket(conn)
        threading.Thread(target=handle_ipc_client, args=(conn,), daemon=True).start()


def pump_ipc_audio_stream(
    conn,
    deliver_frame,
    on_chunk=None,
    frame_size=ULAW_FRAME_BYTES,
    pad_final=True,
    pad_byte=None,
):
    if pad_byte is None:
        pad_byte = b"\x00" if frame_size == ENDPOINT_PCM_FRAME_BYTES else b"\xff"
    pending = bytearray()
    chunk_count = 0
    byte_count = 0
    frame_count = 0
    partial_flushed = False
    while True:
        chunk = conn.recv(65536)
        if not chunk:
            break
        chunk_count += 1
        byte_count += len(chunk)
        if on_chunk is not None:
            on_chunk(chunk_count, byte_count, len(chunk))
        pending.extend(chunk)
        while len(pending) >= frame_size:
            frame = bytes(pending[:frame_size])
            del pending[:frame_size]
            deliver_frame(frame)
            frame_count += 1
    if pad_final and pending:
        deliver_frame(bytes(pending).ljust(frame_size, pad_byte))
        frame_count += 1
        partial_flushed = True
    return chunk_count, byte_count, frame_count, partial_flushed


def broadcast_identity_marker(name, sender):
    values = urllib.parse.urlencode({"name": name or "", "sender": sender or ""})
    return "__OPS_IDENTITY__" + values


def stream_identity(targets):
    if not targets or not targets[-1].startswith("__OPS_IDENTITY__"):
        return {}
    values = urllib.parse.parse_qs(targets.pop().removeprefix("__OPS_IDENTITY__"))
    return {key: values[key][0] for key in ("name", "sender") if key in values}


def handle_prepare(conn, parts, frame_size=ULAW_FRAME_BYTES):
    if len(parts) < 4:
        conn.sendall(b"ERROR\n")
        return
    stream_id = parts[1]
    msg_id = parts[2]
    targets = parts[3:]
    identity = stream_identity(targets)
    internal_codec = configured_internal_streaming_codec()
    target_map = normalize_targets(targets)
    state = create_stream_state(stream_id, target_map)
    dispatch(
        "prepare_audio",
        stream_id,
        msg_id,
        targets,
        metadata={**internal_stream_audio_metadata(internal_codec), **identity},
    )
    ready = state.ready_event.wait(23.0 if DEVICE_MODULES.intersection(target_map) else 10.0)
    log(f"handle_prepare waited stream={stream_id} ready={ready}")
    if DEVICE_MODULES.intersection(target_map) and (not ready or not state.ready_modules):
        finish_stream(stream_id, stopped=True)
        conn.sendall(b"ERROR\n")
        return
    conn.sendall(b"OK\n")
    def deliver_frame(frame):
        for module_name in target_map:
            with loaded_modules_lock:
                mod = loaded_modules.get(module_name)
            if mod and hasattr(mod, "receive_audio"):
                try:
                    mod.receive_audio(
                        endpoint_module_audio_frame(module_name, frame, internal_codec),
                        stream_id,
                    )
                except Exception as exc:
                    log(f"receive_audio error in {module_name}: {exc}")
    def log_chunk(chunk_count, byte_count, last_chunk_size):
        log(
            f"handle_prepare audio_chunk stream={stream_id} chunks={chunk_count} "
            f"bytes={byte_count} last_chunk={last_chunk_size} modules={list(target_map.keys())}"
        )
    chunk_count, byte_count, frame_count, partial_flushed = pump_ipc_audio_stream(
        conn,
        deliver_frame,
        on_chunk=log_chunk,
        frame_size=frame_size,
    )
    log(
        f"handle_prepare stream_end stream={stream_id} chunks={chunk_count} bytes={byte_count} "
        f"frames={frame_count} partial_flushed={partial_flushed}"
    )
    warning_codec = INTERNAL_STREAMING_CODEC_PCM if frame_size == ENDPOINT_PCM_FRAME_BYTES else INTERNAL_STREAMING_CODEC_PCMU
    if byte_count:
        for frame in developer_audio_frames(warning_codec):
            deliver_frame(frame)
            time.sleep(0.02)
    finish_stream(stream_id)


def handle_stream_prepare(
    conn,
    parts,
    action_name,
    frame_size=ULAW_FRAME_BYTES,
    internal_codec=None,
):
    page_debug(f"handle_stream_prepare_start action={action_name} parts={parts}")
    if len(parts) < 4:
        page_debug(f"handle_stream_prepare_bad_parts action={action_name} parts={parts}")
        conn.sendall(b"ERROR\n")
        return
    stream_id = parts[1]
    msg_id = parts[2]
    targets = parts[3:]
    identity = stream_identity(targets)
    multicast_linein_broadcast = "__OPS_RUNTIME_KIND_MULTICAST_LINEIN__" in targets
    linein_broadcast = multicast_linein_broadcast or "__OPS_RUNTIME_KIND_LINEIN__" in targets
    night_ringer_broadcast = "__OPS_RUNTIME_KIND_NIGHT_RINGER__" in targets
    targets = [target for target in targets if target not in {
        "__OPS_RUNTIME_KIND_LINEIN__", "__OPS_RUNTIME_KIND_MULTICAST_LINEIN__", "__OPS_RUNTIME_KIND_NIGHT_RINGER__",
    }]
    if internal_codec is None:
        internal_codec = (
            INTERNAL_STREAMING_CODEC_PCM
            if frame_size == ENDPOINT_PCM_FRAME_BYTES
            else INTERNAL_STREAMING_CODEC_PCMU
        )
    else:
        internal_codec = normalize_internal_streaming_codec(internal_codec)
    try:
        sync_modules()
    except Exception as exc:
        log(f"handle_stream_prepare sync_modules error stream={stream_id}: {exc}")
        page_debug(f"handle_stream_prepare_sync_error stream={stream_id} error={exc.__class__.__name__}: {exc}")
    target_map = normalize_targets(targets)
    if night_ringer_broadcast:
        target_map.pop(web_widget.MODULE, None)
    if not target_map:
        log(f"handle_stream_prepare no_target_modules action={action_name} stream={stream_id} msg={msg_id} targets={targets}")
        page_debug(f"handle_stream_prepare_no_target_modules action={action_name} stream={stream_id} msg={msg_id} targets={targets}")
        conn.sendall(b"ERROR\n")
        return
    state = create_stream_state(stream_id, target_map)
    audio_metadata = internal_stream_audio_metadata(internal_codec)
    audio_metadata.update(identity)
    if linein_broadcast:
        audio_metadata["runtime_kind"] = "multicast_linein" if multicast_linein_broadcast else "linein"
    elif night_ringer_broadcast:
        audio_metadata["runtime_kind"] = night_ringer.RUNTIME_KIND
    page_debug(
        f"handle_stream_prepare_contract action={action_name} stream={stream_id} "
        f"metadata={audio_metadata}"
    )
    dispatch(
        action_name,
        stream_id,
        msg_id,
        targets,
        metadata=audio_metadata,
    )
    ready = state.ready_event.wait(23.0 if DEVICE_MODULES.intersection(target_map) else 10.0)
    log(f"handle_stream_prepare action={action_name} waited stream={stream_id} ready={ready}")
    page_debug(
        f"handle_stream_prepare_ready action={action_name} stream={stream_id} ready={ready} "
        f"ready_modules={sorted(state.ready_modules)} failed_modules={sorted(state.failed_modules)} pending={sorted(state.pending_modules)}"
    )
    failed_modules = sorted(state.failed_modules)
    if not ready or not state.ready_modules:
        finish_stream(stream_id, stopped=True)
        page_debug(
            f"handle_stream_prepare_error action={action_name} stream={stream_id} "
            f"ready_modules={sorted(state.ready_modules)} failed_modules={failed_modules} "
            f"pending={sorted(state.pending_modules)}"
        )
        conn.sendall(b"ERROR\n")
        return
    if failed_modules:
        page_debug(
            f"handle_stream_prepare_partial action={action_name} stream={stream_id} "
            f"ready_modules={sorted(state.ready_modules)} failed_modules={failed_modules} "
            f"pending={sorted(state.pending_modules)}"
        )
    conn.sendall(b"OK\n")
    page_debug(f"handle_stream_prepare_ok action={action_name} stream={stream_id}")
    def deliver_frame(frame):
        for module_name in target_map:
            with loaded_modules_lock:
                mod = loaded_modules.get(module_name)
            if mod and hasattr(mod, "receive_audio"):
                try:
                    mod.receive_audio(
                        endpoint_module_audio_frame(module_name, frame, internal_codec),
                        stream_id,
                    )
                except Exception as exc:
                    log(f"receive_audio error in {module_name}: {exc}")
                    page_debug(f"receive_audio_error module={module_name} stream={stream_id} error={exc.__class__.__name__}: {exc}")
    def log_chunk(chunk_count, byte_count, last_chunk_size):
        if chunk_count == 1 or chunk_count % 50 == 0:
            page_debug(
                f"handle_stream_prepare_audio action={action_name} stream={stream_id} "
                f"chunks={chunk_count} bytes={byte_count} last_chunk={last_chunk_size} modules={list(target_map.keys())}"
            )
        log(
            f"handle_stream_prepare action={action_name} audio_chunk stream={stream_id} "
            f"chunks={chunk_count} bytes={byte_count} last_chunk={last_chunk_size} modules={list(target_map.keys())}"
        )
    chunk_count, byte_count, frame_count, partial_flushed = pump_ipc_audio_stream(
        conn,
        deliver_frame,
        on_chunk=log_chunk,
        frame_size=frame_size,
    )
    page_debug(
        f"handle_stream_prepare_end action={action_name} stream={stream_id} "
        f"chunks={chunk_count} bytes={byte_count} frames={frame_count} partial_flushed={partial_flushed}"
    )
    finish_stream(stream_id)


def handle_sendmsg(conn, parts):
    if len(parts) < 4:
        conn.sendall(b"ERROR\n")
        return
    stream_id = parts[1]
    msg_id = parts[2]
    targets = parts[3:]
    log(f"handle_sendmsg stream={stream_id} msg={msg_id} targets={targets}")
    dispatch("sendmsg", stream_id, msg_id, targets)
    conn.sendall(b"DONE\n")


@dataclass
class BroadcastDelivery:
    priority: str
    recipients: dict
    has_audio: bool
    groups: frozenset = field(default_factory=frozenset)
    interrupted: threading.Event = field(default_factory=threading.Event)

    def overlaps(self, other):
        if self.groups and other.groups and (
            self.groups & other.groups or "0" in self.groups or "0" in other.groups
        ):
            return True
        for module in self.recipients.keys() & other.recipients.keys():
            ours = self.recipients[module]
            theirs = other.recipients[module]
            if ours & theirs or {"0", "all"} & (ours | theirs):
                return True
        return False


class BroadcastDeliveryQueue:
    def __init__(self):
        self.changed = threading.Condition()
        self.waiting = {}
        self.playing = {}

    def _can_start(self, stream_id, delivery):
        emergency = delivery.priority == "Emergency"
        if emergency and not delivery.has_audio:
            return True
        for other_id, other in self.waiting.items():
            if other_id == stream_id:
                break
            if other.priority == delivery.priority and delivery.overlaps(other):
                return False
        if not emergency:

            for other in self.waiting.values():
                takes_precedence = other.priority == "Emergency" or (
                    delivery.priority == "Low" and other.priority == "High"
                )
                if takes_precedence and other.has_audio and delivery.overlaps(other):
                    return False

        overlapping = [other for other in self.playing.values() if delivery.overlaps(other)]
        if not emergency:
            return not overlapping
        if any(other.priority == "Emergency" for other in overlapping):
            return False
        for other in overlapping:
            other.interrupted.set()
        return not overlapping

    def acquire(self, stream_id, delivery, check_pending):
        with self.changed:
            self.waiting[stream_id] = delivery
        try:
            while True:
                status = check_pending()
                if status:
                    return status
                with self.changed:
                    if self._can_start(stream_id, delivery):
                        if delivery.has_audio:
                            self.playing[stream_id] = delivery
                        return None
                    self.changed.wait(timeout=0.5)
        finally:
            with self.changed:
                del self.waiting[stream_id]
                self.changed.notify_all()

    def release(self, stream_id):
        with self.changed:
            if self.playing.pop(stream_id, None) is not None:
                self.changed.notify_all()


broadcast_delivery_queue = BroadcastDeliveryQueue()


def broadcast_group_deliveries(broadcast):
    groups = recipient_group_ids(broadcast.get("groups"))
    all_groups = "0" in groups
    if (
        (len(groups) < 2 and not all_groups)
        or broadcast.get("monitor_child")
        or broadcast.get("delivery_parent_id")
    ):
        return []

    explicit = broadcast.get("explicit_targets") is not None
    remaining_targets = set(broadcast_target_tokens(broadcast)) if explicit else set()
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            rows = fetch_group_rows(cur, None if all_groups else groups)
            if all_groups and not explicit and regular_group_targets(rows):
                cur.execute("SELECT id FROM users")
                remaining_targets = set(broadcast_target_tokens({
                    **broadcast,
                    "explicit_targets": ["guest", *(f"user/{row[0]}" for row in cur.fetchall())],
                }))
    finally:
        conn.close()
    rows_by_id = {str(row["id"]): row for row in rows}
    if all_groups:
        groups = [group for group in rows_by_id if group != "0"]
    batches = []
    assigned_targets = set()
    for group in groups:
        row = rows_by_id.get(group)
        if not row:
            continue
        targets = broadcast_target_tokens({
            **broadcast,
            "explicit_targets": regular_group_targets([row]),
        })
        targets = [
            target for target in targets
            if target not in assigned_targets and (not explicit or target in remaining_targets)
        ]
        if not targets:
            continue
        assigned_targets.update(targets)
        batches.append((group, targets))
    unassigned = remaining_targets - assigned_targets
    if unassigned:
        batches.append(("", sorted(unassigned)))
    if len(batches) < 2:
        return []

    deliveries = []
    for group, targets in batches:
        child_stream_id = uuid.uuid4().hex
        child = dict(
            broadcast,
            id=uuid.uuid4().hex,
            groups=group or broadcast["groups"],
            explicit_targets=targets,
            delivery=f"{QUEUED_DELIVERY_PREFIX}{child_stream_id}",
            delivery_group=group,
            delivery_parent_id=broadcast["id"],
            source_broadcast_id=broadcast["id"],
        )
        deliveries.append((child_stream_id, child))
    return deliveries


def deliver_broadcast_groups(stream_id, broadcast_id, deliveries):
    if not stage_broadcast_delivery_groups(broadcast_id, stream_id, [child for _, child in deliveries]):
        return "expired"
    with ThreadPoolExecutor(max_workers=len(deliveries)) as workers:
        tasks = [
            workers.submit(finish_claimed_broadcast_delivery, child_stream_id, child["id"], "group_delivery", group_delivery=True)
            for child_stream_id, child in deliveries
        ]
        results = []
        for task in tasks:
            try:
                results.append(task.result())
            except Exception as exc:
                log(f"group_delivery error broadcast={broadcast_id}: {exc}")
                results.append("failed")
    for status in ("sent", "stopped", "failed", "cancelled", "dropped", "expired"):
        if status in results:
            return status


def broadcast_queue_status(broadcast_id, parent_id=None):
    if not fetch_broadcast(broadcast_id):
        return "expired"
    if active_broadcast_stop_requested(broadcast_id) or (
        parent_id and active_broadcast_stop_requested(parent_id)
    ):
        return "cancelled"
    return None


def deliver_broadcast(stream_id, broadcast_id):
    with contextlib.ExitStack() as resources:
        return deliver_broadcast_to_targets(stream_id, broadcast_id, resources)


def deliver_broadcast_to_targets(stream_id, broadcast_id, resources):
    from clientd import (
        send_stream_frame,
        start_desktop_broadcast_stream,
    )

    broadcast = fetch_broadcast(broadcast_id)
    if not broadcast:
        log(f"handle_broadcast missing broadcast={broadcast_id}")
        return "failed"
    is_bell = record_is_bell(broadcast)
    if is_bell and not read_bells_enabled(get_db_connection):
        return "dropped"
    broadcast, should_drop, recipients_changed = apply_broadcast_recipient_policy(broadcast)
    if recipients_changed:
        try:
            update_broadcast_history_groups(broadcast_id, broadcast.get("groups") or "")
        except Exception as exc:
            log(f"broadcast recipient policy history update error broadcast={broadcast_id}: {exc}")
    if should_drop:
        log(f"handle_broadcast dropped broadcast={broadcast_id}: sending to all recipients is disabled")
        return "dropped"
    parent_id = broadcast.get("delivery_parent_id")
    if active_broadcast_stop_requested(broadcast_id) or (
        parent_id and active_broadcast_stop_requested(parent_id)
    ):
        return "cancelled"
    deliveries = broadcast_group_deliveries(broadcast)
    if deliveries:
        return deliver_broadcast_groups(stream_id, broadcast_id, deliveries)
    targets = broadcast_target_tokens(broadcast)
    broadcast["shortmessage"] = developer_short_message(broadcast.get("shortmessage") or "")
    msg_type = broadcast.get("type")
    internal_codec = configured_internal_streaming_codec() if is_audio_type(msg_type) else None
    audio_files = broadcast.get("audio") or ""
    first_frame = None
    if internal_codec is not None:
        gen = resources.enter_context(contextlib.closing(broadcast_audio_frames(audio_files, internal_codec)))
        first_frame = next(gen, None)
    target_map = normalize_targets(targets) if targets else {}
    recipients = {module: set(sub_targets) for module, sub_targets in target_map.items()}
    desktop_targets = {token for token in targets if token == "guest" or token.startswith("user/")}
    explicit = broadcast.get("explicit_targets")
    if parent_id:
        groups = frozenset(recipient_group_ids(broadcast.get("delivery_group")))
    else:
        groups = frozenset(recipient_group_ids(broadcast.get("groups"))) if not explicit else frozenset()
    if "0" in groups:
        desktop_targets.add("all")
    if desktop_targets:
        recipients["desktop"] = desktop_targets
    priority = str(broadcast.get("priority") or "").strip().title()
    if priority not in MESSAGE_PRIORITY_ORDER:
        priority = "Normal"
    delivery = BroadcastDelivery(priority, recipients, first_frame is not None and bool(recipients), groups)
    status = broadcast_delivery_queue.acquire(
        stream_id, delivery, lambda: broadcast_queue_status(broadcast_id, parent_id),
    )
    if status:
        return status
    if delivery.interrupted.is_set():
        return "cancelled"
    dispatching = f"sending:dispatching:{stream_id}"
    if not mark_active_broadcast_delivery(broadcast_id, dispatching):
        return "expired"
    broadcast["delivery"] = dispatching

    try:
        from srv.email_delivery import queue_broadcast_email

        email_queued = queue_broadcast_email(broadcast, targets, internal_codec)
    except Exception as exc:
        email_queued = False
        log(f"Could not queue broadcast email for {broadcast_id}: {type(exc).__name__}")
    desktop_targeted = any(
        token == "guest" or str(token or "").strip().startswith("user/")
        for token in targets
    )
    if not targets:
        if email_queued:
            return "sent"
        log(f"handle_broadcast no_targets stream={stream_id} broadcast={broadcast_id} groups={broadcast.get('groups')}")
        return "failed"
    selected_font = str(broadcast.get("font") or "").strip()
    font_record = None
    if selected_font:
        from srv.web.font_support import system_fonts

        font_record = system_fonts().get(selected_font)
    metadata = {
        "broadcast_id": broadcast_id,
        "groups": str(broadcast.get("groups") or ""),
        "type": msg_type,
        "name": broadcast.get("name") or "",
        "icon": broadcast.get("icon") or "",
        "source_module": broadcast.get("source_module") or ("bell" if is_bell else broadcast.get("runtime_kind")) or "",
        "sender": broadcast.get("sender") or "",
        "priority": broadcast.get("priority") or "",
        "template_id": broadcast.get("template_id") or "",
        "vendor_specific": broadcast.get("vendor_specific") or "",
        "expires": broadcast.get("expires"),
        "expires_rule": broadcast.get("expires_rule") or "",
        "issued": broadcast.get("issued"),
        "shortmessage": broadcast.get("shortmessage") or "",
        "longmessage": broadcast.get("longmessage") or "",
        "audio": audio_files,
        "image": broadcast.get("image") or "",
        "color": broadcast.get("color") or "",
        "font": selected_font,
        "font_url": f"/message-fonts/{font_record['id']}" if font_record else "",
    }
    if internal_codec is not None:
        use_pcm = internal_streaming_uses_pcm(internal_codec)
        metadata.update(internal_stream_audio_metadata(internal_codec))
        if first_frame is not None:
            endpoint_state = None
            if target_map:
                endpoint_state = create_stream_state(stream_id, target_map)
                dispatch("prepare_audio", stream_id, broadcast_id, targets, metadata,
                         public_message=broadcast.get("public_message"))
            desktop_sock = None
            desktop_result = {}
            if desktop_targeted or not (is_bell and broadcast.get("explicit_targets")):
                try:
                    desktop_sock, desktop_result = start_desktop_broadcast_stream(
                        broadcast_id,
                        codec=internal_codec if use_pcm else "mulaw",
                        sample_rate=ENDPOINT_PCM_SAMPLE_RATE if use_pcm else 8000,
                        broadcast=broadcast,
                    )
                    if desktop_sock is not None:
                        resources.callback(desktop_sock.close)
                except Exception as exc:
                    desktop_sock = None
                    desktop_result = {}
                    log(f"desktop broadcast start error broadcast={broadcast_id}: {exc}")
            desktop_matched = int(desktop_result.get("matched") or 0)
            if not target_map and desktop_matched <= 0 and not desktop_targeted:
                log(f"handle_broadcast no_target_modules stream={stream_id} broadcast={broadcast_id} targets={targets}")
                if endpoint_state is not None:
                    pop_stream_state(stream_id)
                return "failed"
            if endpoint_state is not None:
                ready_deadline = time.monotonic() + (23.0 if DEVICE_MODULES.intersection(target_map) else 10.0)
                while not delivery.interrupted.is_set():
                    remaining = ready_deadline - time.monotonic()
                    if remaining <= 0 or endpoint_state.ready_event.wait(min(0.1, remaining)):
                        break
                ready = endpoint_state.ready_event.is_set()
                log(
                    f"handle_broadcast endpoints_ready stream={stream_id} ready={ready} "
                    f"ready_modules={sorted(endpoint_state.ready_modules)} "
                    f"failed_modules={sorted(endpoint_state.failed_modules)} "
                    f"pending={sorted(endpoint_state.pending_modules)}"
                )
                if delivery.interrupted.is_set():
                    return "stopped"
                if not endpoint_state.ready_modules and desktop_matched <= 0:
                    finish_stream(stream_id, stopped=True)
                    log(f"handle_broadcast all endpoints failed stream={stream_id} broadcast={broadcast_id}")
                    return "failed"
            recording = None
            try:
                recording = BroadcastRecordingWriter(broadcast_id, internal_codec)
                resources.callback(recording.close)
            except Exception as exc:
                log(f"broadcast recording start error broadcast={broadcast_id}: {exc}")
            frame_duration = 160 / 8000



            next_send_time = time.perf_counter()
            stop_check_interval = max(1, int(0.5 / frame_duration))
            frames_since_stop_check = 0
            stopped = False

            def deliver_endpoint_frame(endpoint_frame):
                for module_name in target_map:
                    with loaded_modules_lock:
                        mod = loaded_modules.get(module_name)
                    if mod and hasattr(mod, "receive_audio"):
                        try:
                            mod.receive_audio(
                                endpoint_module_audio_frame(module_name, endpoint_frame, internal_codec),
                                stream_id,
                            )
                        except Exception as exc:
                            log(f"receive_audio error in {module_name}: {exc}")

            mark_active_broadcast_delivery(broadcast_id, f"sending:playing:{stream_id}")
            for frame in itertools.chain([first_frame], gen):
                if delivery.interrupted.is_set():
                    stopped = True
                    break
                if frames_since_stop_check <= 0:
                    frames_since_stop_check = stop_check_interval
                    if broadcast_queue_status(broadcast_id, parent_id):
                        stopped = True
                        break
                frames_since_stop_check -= 1
                if recording is not None:
                    try:
                        recording.write_frame(frame)
                    except Exception as exc:
                        log(f"broadcast recording write error broadcast={broadcast_id}: {exc}")
                        try:
                            recording.close()
                        except Exception:
                            pass
                        recording = None
                if desktop_sock is not None:
                    try:
                        send_stream_frame(desktop_sock, frame)
                    except Exception as exc:
                        log(f"desktop broadcast frame error broadcast={broadcast_id}: {exc}")
                        desktop_sock.close()
                        desktop_sock = None
                if target_map:
                    deliver_endpoint_frame(frame)
                next_send_time += frame_duration
                sleep_time = next_send_time - time.perf_counter()
                if sleep_time > 0:
                    time.sleep(sleep_time)
                else:



                    next_send_time = time.perf_counter()
            mark_active_broadcast_delivery(broadcast_id, dispatching)
            try:
                if desktop_sock is not None:
                    desktop_sock.close()
            except Exception:
                pass
            if target_map:
                finish_stream(stream_id, stopped=stopped)
            recording_path = ""
            if recording is not None:
                try:
                    recording.close()
                    recording_path = str(recording.path)
                except Exception as exc:
                    log(f"broadcast recording close error broadcast={broadcast_id}: {exc}")
            if recording_path and web_widget.MODULE in target_map:
                with loaded_modules_lock:
                    widget_output = loaded_modules.get(web_widget.MODULE)
                if widget_output is not None:
                    try:
                        widget_output.archive_audio(broadcast_id, recording.path, RUNTIME_DIR)
                    except Exception as exc:
                        log(f"web widget audio archive error broadcast={broadcast_id}: {exc}")
            if recording_path:
                try:
                    if not save_active_broadcast_recording(broadcast_id, recording_path, recording.sample_rate):
                        recording.path.unlink(missing_ok=True)
                except Exception as exc:
                    log(f"broadcast recording persist error broadcast={broadcast_id}: {exc}")
            return "stopped" if stopped else "sent"
        log(f"handle_broadcast audio_type_no_audio broadcast={broadcast_id} audio={audio_files}")
    dispatch("sendmsg", stream_id, broadcast_id, targets, metadata,
             public_message=broadcast.get("public_message"))
    return "stopped" if active_broadcast_stop_requested(broadcast_id) else "sent"


def finish_claimed_broadcast_delivery(stream_id, broadcast_id, source, *, group_delivery=False):
    try:
        if not group_delivery:
            try:
                sync_modules()
            except Exception as exc:
                log(f"{source} sync_modules error broadcast={broadcast_id}: {exc}")
        broadcast = fetch_broadcast(broadcast_id)
        try:
            status = deliver_broadcast(stream_id, broadcast_id) if broadcast else "expired"
        except Exception:
            mark_active_broadcast_delivery(broadcast_id, "failed")
            raise
        clear_active_broadcast_stop_request(broadcast_id)
        if status != "expired" and not fetch_broadcast(broadcast_id):
            status = "expired"
        history_status = status
        active_status = status
        if status == "stopped":
            persistent = bool(broadcast) and not record_is_bell(broadcast) and not record_is_immediate(broadcast)
            history_status = "stopped" if persistent else "cancelled"
        elif status == "dropped":
            history_status = active_status = "cancelled"
        if not group_delivery:
            mark_broadcast_history_delivery(broadcast_id, history_status)
        if status != "expired":
            mark_active_broadcast_delivery(broadcast_id, active_status)
        log(f"{source} {status} broadcast={broadcast_id} stream={stream_id}")
        return status
    finally:
        try:
            with stream_states_lock:
                unfinished = stream_id in stream_states
            if unfinished:
                finish_stream(stream_id, stopped=True)
        finally:
            broadcast_delivery_queue.release(stream_id)
            with broadcast_delivery_lock:
                broadcast_delivery_ids.discard(broadcast_id)


def handle_broadcast(conn, parts):
    if len(parts) < 3:
        conn.sendall(b"ERROR\n")
        return
    stream_id = parts[1]
    broadcast_id = parts[2]
    with broadcast_delivery_lock:
        if broadcast_id in broadcast_delivery_ids:
            log(f"handle_broadcast already_in_progress broadcast={broadcast_id} stream={stream_id}")
            conn.sendall(b"DONE\n")
            return
        broadcast_delivery_ids.add(broadcast_id)
    if not claim_broadcast_delivery(broadcast_id, stream_id):
        with broadcast_delivery_lock:
            broadcast_delivery_ids.discard(broadcast_id)
        log(f"handle_broadcast claim_skipped broadcast={broadcast_id} stream={stream_id}")
        conn.sendall(b"DONE\n")
        return
    threading.Thread(
        target=finish_claimed_broadcast_delivery,
        args=(stream_id, broadcast_id, "handle_broadcast"),
        daemon=True,
    ).start()
    conn.sendall(b"DONE\n")


def handle_active_store(conn, parts):
    if len(parts) < 2:
        send_ipc_json(conn, {"ok": False, "error": "missing payload"})
        return
    try:
        record = decode_ipc_json_token(parts[1])
        if not isinstance(record, dict):
            raise ValueError("payload must be an object")
        record = hydrate_active_record_from_history(record)
        broadcast_id = put_active_broadcast(record)
        send_ipc_json(conn, {"ok": True, "id": broadcast_id})
    except Exception as exc:
        log(f"handle_active_store error: {exc}")
        send_ipc_json(conn, {"ok": False, "error": str(exc)})


def handle_active_expire_template_ids(conn, parts):
    if len(parts) < 2:
        send_ipc_json(conn, {"ok": False, "error": "missing payload"})
        return
    try:
        payload = decode_ipc_json_token(parts[1])
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        removed_ids = expire_active_broadcasts_by_template_ids(
            payload.get("template_ids") or [],
            exclude_broadcast_ids=payload.get("exclude_broadcast_ids") or [],
        )
        send_ipc_json(conn, {"ok": True, "removed_ids": removed_ids})
    except Exception as exc:
        log(f"handle_active_expire_template_ids error: {exc}")
        send_ipc_json(conn, {"ok": False, "error": str(exc)})


def handle_active_expire_triggered(conn, parts):
    if len(parts) < 2:
        send_ipc_json(conn, {"ok": False, "error": "missing payload"})
        return
    try:
        payload = decode_ipc_json_token(parts[1])
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        removed_ids = expire_active_broadcasts_triggered_by_template(payload.get("template_id"))
        send_ipc_json(conn, {"ok": True, "removed_ids": removed_ids})
    except Exception as exc:
        log(f"handle_active_expire_triggered error: {exc}")
        send_ipc_json(conn, {"ok": False, "error": str(exc)})


def deliver_pending_broadcast(broadcast_id):
    stream_id = uuid.uuid4().hex
    with broadcast_delivery_lock:
        if broadcast_id in broadcast_delivery_ids:
            log(f"broadcast_watcher already_in_progress broadcast={broadcast_id} stream={stream_id}")
            return
        broadcast_delivery_ids.add(broadcast_id)
    if not claim_broadcast_delivery(broadcast_id, stream_id):
        with broadcast_delivery_lock:
            broadcast_delivery_ids.discard(broadcast_id)
        log(f"broadcast_watcher claim_skipped broadcast={broadcast_id} stream={stream_id}")
        return
    finish_claimed_broadcast_delivery(stream_id, broadcast_id, "broadcast_watcher")


def broadcast_watcher_loop():
    log("broadcast_watcher polling interval=0.05s")
    next_file_expiration_check = 0.0
    while not broadcast_watcher_stop.is_set():
        try:
            for broadcast_id in fetch_pending_broadcast_ids():
                threading.Thread(
                    target=deliver_pending_broadcast,
                    args=(broadcast_id,),
                    daemon=True,
                ).start()
            now = time.monotonic()
            if now >= next_file_expiration_check:
                next_file_expiration_check = now + 1.0
                with loaded_modules_lock:
                    archive_output = loaded_modules.get(save_to_file.MODULE)
                if archive_output is not None:
                    archive_output.poll_expirations()
        except Exception as exc:
            log(f"broadcast_watcher error: {exc}")
        broadcast_watcher_stop.wait(0.05)


def handle_ready(conn, parts):
    if len(parts) >= 3:
        log(f"handle_ready module={parts[1]} stream={parts[2]}")
        mark_ready(parts[1], parts[2])
    conn.sendall(b"ACK\n")


def normalize_module_status_endpoints(module_info):
    endpoints = module_info.get("endpoints")
    if not isinstance(endpoints, list):
        endpoints = []
        module_info["endpoints"] = endpoints
    for endpoint in endpoints:
        if not isinstance(endpoint, dict):
            continue
        direction = str(endpoint.get("direction") or endpoint.get("input_type") or "").lower()
        if "output" in direction:
            endpoint.setdefault("bell_capable", True)
            capabilities = endpoint.get("capabilities")
            if not isinstance(capabilities, list):
                capabilities = []
            if endpoint["bell_capable"] and "bells" not in capabilities:
                capabilities.append("bells")
            endpoint["capabilities"] = capabilities
    module_info["count"] = len(endpoints)
    return module_info


def normalize_status_collection_error(exc):
    if isinstance(exc, json.JSONDecodeError):
        if exc.pos == 0:
            return "Module returned an empty or invalid JSON response"
        return f"Module returned invalid JSON: {exc}"
    return str(exc)


def cached_module_status_entry(module_name):
    with module_status_lock:
        entry = module_status_cache.get(module_name)
        if entry is None:
            return None
        return dict(entry)


def start_module_status_collection(module_name, builder):
    with module_status_lock:
        existing = module_status_tasks.get(module_name)
        if existing is not None and existing["thread"].is_alive():
            if (time.monotonic() - existing.get("started_at", 0.0)) <= MODULE_STATUS_TASK_STALE_SECONDS:
                return existing
            module_status_tasks.pop(module_name, None)
            log(f"module_status stale task discarded module={module_name}")
        state = {
            "module_name": module_name,
            "done": threading.Event(),
            "started_at": time.monotonic(),
        }
        module_status_tasks[module_name] = state

    def worker():
        payload = None
        error = None
        try:
            payload = builder()
            if not isinstance(payload, dict):
                payload = {}
        except Exception as exc:
            error = normalize_status_collection_error(exc)
        with module_status_lock:
            existing_cache = module_status_cache.get(module_name)
            cache_entry = {
                "payload": payload,
                "error": error,
                "warning": None,
                "started_at": state["started_at"],
                "updated_at": time.monotonic(),
            }
            if error and existing_cache and not existing_cache.get("error") and isinstance(existing_cache.get("payload"), dict):
                cache_entry["payload"] = dict(existing_cache["payload"])
                cache_entry["error"] = None
                cache_entry["warning"] = error
                log(f"module_status refresh failed module={module_name}: {error}; keeping last good payload")
            if existing_cache is None or existing_cache.get("started_at", 0.0) <= state["started_at"]:
                module_status_cache[module_name] = cache_entry
            current = module_status_tasks.get(module_name)
            if current is state:
                module_status_tasks.pop(module_name, None)
        state["done"].set()

    state["thread"] = threading.Thread(target=worker, daemon=True)
    state["thread"].start()
    return state


def resolve_module_status(module_name, display_name, timeout_seconds, **fallback_fields):
    cached = cached_module_status_entry(module_name)
    if module_name not in DEVICE_MODULES and cached is not None and (time.monotonic() - cached.get("updated_at", 0.0)) <= MODULE_STATUS_CACHE_TTL:
        return finalize_module_status(module_name, display_name, cached, **fallback_fields)
    return finish_module_status_collection(module_name, display_name, timeout_seconds, cached, **fallback_fields)


def finish_module_status_collection(module_name, display_name, timeout_seconds, cached_entry=None, **fallback_fields):
    with module_status_lock:
        state = module_status_tasks.get(module_name)
    if state is not None:
        state["done"].wait(max(0.0, timeout_seconds))
    cached = cached_module_status_entry(module_name)
    if cached is not None and (state is None or state["done"].is_set()):
        return finalize_module_status(module_name, display_name, cached, **fallback_fields)
    if cached_entry is not None:
        return finalize_module_status(module_name, display_name, cached_entry, **fallback_fields)
    if state is not None and not state["done"].is_set():
        timed_out = {
            "module": module_name,
            "display_name": display_name or module_name,
            "count": 0,
            "endpoints": [],
            "error": "Timed out while collecting endpoint status",
        }
        timed_out.update(fallback_fields)
        return timed_out
    failed = {
        "module": module_name,
        "display_name": display_name or module_name,
        "count": 0,
        "endpoints": [],
        "error": "Endpoint status unavailable",
    }
    failed.update(fallback_fields)
    return failed


def finalize_module_status(module_name, display_name, cached_entry, **fallback_fields):
    if cached_entry.get("error"):
        failed = {
            "module": module_name,
            "display_name": display_name or module_name,
            "count": 0,
            "endpoints": [],
            "error": cached_entry["error"],
        }
        failed.update(fallback_fields)
        return failed
    payload = cached_entry.get("payload") or {}
    payload["module"] = payload.get("module") or module_name
    payload["display_name"] = payload.get("display_name") or display_name or payload["module"]
    if cached_entry.get("warning") and not payload.get("warning"):
        payload["warning"] = cached_entry["warning"]
    for key, value in fallback_fields.items():
        payload.setdefault(key, value)
    return normalize_module_status_endpoints(payload)


def handle_list_endpoints(conn):
    sync_error = None
    try:
        schedule_module_sync()
    except Exception as exc:
        sync_error = str(exc)
        log(f"list_endpoints sync error: {exc}")
    with loaded_modules_lock:
        modules_snapshot = list(loaded_modules.items())
        load_errors_snapshot = dict(module_load_errors)
    modules = []
    pending = []
    if not any(module_name == "siptrunks" for module_name, _mod in modules_snapshot):
        pending.append(
            (
                "siptrunks",
                "SIP Trunks",
                {
                    "system_builtin": True,
                    "enabled": True,
                    "loaded": True,
                    "trusted": True,
                    "can_load": True,
                },
            )
        )
        start_module_status_collection("siptrunks", get_siptrunks_endpoint_status)
    for module_name, mod in modules_snapshot:
        fallback = {
            "input_capable": module_is_input_capable(module_name),
            "output_capable": module_is_output_capable(module_name, mod),
        }
        if hasattr(mod, "get_endpoint_status"):
            pending.append((module_name, module_name, fallback))
            start_module_status_collection(module_name, mod.get_endpoint_status)
        else:
            module_info = {
                "module": module_name,
                "display_name": module_name,
                "count": 0,
                "endpoints": [],
                "error": "Module does not support endpoint status",
                **fallback,
            }
            modules.append(module_info)
    deadline = time.monotonic() + LIST_ENDPOINTS_STATUS_TIMEOUT
    for module_name, display_name, fallback in pending:
        remaining = deadline - time.monotonic()
        module_info = resolve_module_status(module_name, display_name, remaining, **fallback)
        if module_info.get("error"):
            log(f"get_endpoint_status error in {module_name}: {module_info['error']}")
        modules.append(module_info)
    for module_name, error in sorted(load_errors_snapshot.items()):
        modules.append(
            {
                "module": module_name,
                "display_name": module_name,
                "count": 0,
                "endpoints": [],
                "error": error,
            }
        )
    response = {
        "ok": True,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "modules": modules,
    }
    if sync_error:
        response["warning"] = sync_error
    conn.sendall(json.dumps(response, default=str).encode("utf-8") + b"\n")


def default_module_info(module_name):
    return {
        "module": module_name,
        "name": module_name,
        "developer": "",
        "description": "",
        "input_type": "Output",
        "minimum_ops_version": OPS_VERSION,
        "requirements": [],
    }


def module_info_from_manifest(module_name, entry):
    info_path = Path(entry).parent.parent / "manifest.json"
    if not info_path.exists():
        return None
    try:
        manifest = json.loads(info_path.read_text(encoding="utf-8"))
    except Exception as exc:
        log(f"manifest.json parse error in {module_name}: {exc}")
        return None
    try:
        input_type = normalize_module_type(manifest.get("input_type") or manifest.get("type"))
    except ValueError as exc:
        log(f"manifest module type error in {module_name}: {exc}")
        return None
    info = {
        "module": module_name,
        "name": manifest.get("name") or module_name,
        "developer": manifest.get("developer") or manifest.get("author") or "",
        "description": manifest.get("description") or manifest.get("desp") or "",
        "input_type": input_type,
        "minimum_ops_version": manifest.get("minimum_ops_version") or OPS_VERSION,
        "requirements": manifest.get("requirements") or [],
    }
    version = manifest.get("version")
    updated = manifest.get("updated")
    if version:
        info["version"] = version
    if updated:
        info["updated"] = updated
    return info


def module_info_from_entry(module_name, entry):
    info = default_module_info(module_name)
    manifest_info = module_info_from_manifest(module_name, entry)
    if manifest_info is not None:
        info.update(manifest_info)
    info["module"] = module_name
    info["name"] = info.get("name") or module_name
    info["input_type"] = info.get("input_type") or "Output"
    return info


def handle_list_endpoint_modules(conn):
    sync_error = None
    try:
        schedule_module_sync()
    except Exception as exc:
        sync_error = str(exc)
        log(f"list_endpoint_modules sync error: {exc}")
    packages = discover_endpoint_modules(extract_if_trusted=True)
    upsert_module_package_registry(packages)
    discovered = discover_modules()
    states = module_enabled_states(discovered)
    with loaded_modules_lock:
        loaded_names = sorted(loaded_modules.keys())
    modules = []
    for module_name in sorted(packages):
        package = packages[module_name]
        manifest = package.get("manifest") or {}
        verification = package.get("verification") or {}
        trusted = bool(package.get("trusted"))
        can_load = endpoint_module_can_load(package)
        if can_load and not trusted:
            info = default_module_info(module_name)
            info.update(manifest)
            web_path = Path(package["web_path"])
        elif module_name in discovered:
            info = module_info_from_entry(module_name, discovered[module_name])
            web_path = Path(package.get("web_path") or "")
        else:
            info = default_module_info(module_name)
            info.update(
                {
                    "name": manifest.get("name") or module_name,
                    "developer": manifest.get("developer") or manifest.get("author") or "",
                    "description": manifest.get("description") or "",
                    "input_type": manifest.get("input_type") or manifest.get("type") or "Output",
                    "version": manifest.get("version") or "",
                    "minimum_ops_version": manifest.get("minimum_ops_version") or OPS_VERSION,
                    "requirements": manifest.get("requirements") or [],
                }
            )
            web_path = Path()
        if module_name in {MULTICAST_RTP_MODULE, SOUND_CARD_MODULE}:
            info["input_type"] = "Input+Output"
        if module_name == MULTICAST_RTP_MODULE:
            info["description"] = MULTICAST_RTP_DESCRIPTION
        info["enabled"] = bool(states.get(module_name)) if can_load else False
        info["loaded"] = module_name in loaded_names
        info["trusted"] = trusted
        info["signature_state"] = verification.get("signature_state") or "unsigned"
        info["signature_label"] = verification.get("signature_label") or ""
        info["signer"] = verification.get("organization") or ""
        info["load_error"] = "" if can_load else package.get("load_error") or "This module is unsigned and cannot be verified"
        info["can_load"] = can_load
        info["input_capable"] = module_type_has_input(info.get("input_type"))
        info["output_capable"] = module_type_has_output(info.get("input_type"))
        web_mod = None
        if can_load and (web_path / "web.py").is_file():
            try:
                web_mod = load_endpoint_web_module(module_name, missing_ok=True)
            except Exception:
                web_mod = None
        info["has_forms"] = bool(getattr(web_mod, "forms", None))
        info["has_settings_page"] = bool(getattr(web_mod, "render_settings", None))
        modules.append(info)
    response = {
        "ok": True,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "modules": modules,
    }
    if sync_error:
        response["warning"] = sync_error
    conn.sendall(json.dumps(response, default=str).encode("utf-8") + b"\n")


def handle_ipc_client(conn):
    parts = []
    try:
        line = recv_line(conn)
        if not line:
            return
        parts = line.decode("utf-8", errors="ignore").strip().split()
        if not parts:
            return
        command = parts[0]
        if command == "PROVISION_SYNC":
            provisioning.handle_sync(conn, parts)
            return
        if command == "PLUGIN_SIP":
            from srv.plugin_sip import handle_ipc

            handle_ipc(conn, parts)
            return
        if command == "NIGHT_RINGER_BLF":
            from sip.index import sip_server
            from srv import plugin_sip

            token = plugin_sip.runtime_token
            if len(parts) != 4 or not token or not hmac.compare_digest(parts[1].encode(), token.encode()):
                send_ipc_json(conn, {"ok": False, "error": "Unauthorized BLF check."})
                return
            try:
                status = sip_server.night_ringers.probe(sip_server, parts[2], parts[3])
                send_ipc_json(conn, {"ok": True, "status": status})
            except ValueError as exc:
                send_ipc_json(conn, {"ok": False, "error": str(exc)})
            except OSError:
                send_ipc_json(conn, {"ok": False, "error": "Error getting BLF status."})
            return
        if command == "PLUGIN_SOUND":
            from srv.plugin_sound import authorized_request

            if not authorized_request(parts):
                send_ipc_json(conn, {"ok": False, "error": "Unauthorized sound card request."})
                return
            try:
                payload = decode_ipc_json_token(parts[2])
                if not isinstance(payload, dict):
                    raise ValueError("Invalid plugin sound card request.")
                send_ipc_json(conn, {"ok": True, "result": plugin_sound_request(payload)})
            except (ValueError, OSError) as exc:
                send_ipc_json(conn, {"ok": False, "error": str(exc)})
            return
        log(f"handle_ipc_client command={command} parts={parts}")
        if command in {"PREPARELIVE", "PREPARELIVEPCM"}:
            page_debug(f"ipc_preparelive_received parts={parts}")
        if command == "PREPARE":
            handle_prepare(conn, parts)
        elif command == "PREPAREPCM":
            handle_prepare(conn, parts, frame_size=ENDPOINT_PCM_FRAME_BYTES)
        elif command == "PREPARELIVE":
            handle_stream_prepare(
                conn,
                parts,
                "prepare_livepage",
                internal_codec=INTERNAL_STREAMING_CODEC_PCMU,
            )
        elif command == "PREPARELIVEPCM":
            handle_stream_prepare(
                conn,
                parts,
                "prepare_livepage",
                frame_size=ENDPOINT_PCM_FRAME_BYTES,
                internal_codec=INTERNAL_STREAMING_CODEC_PCM,
            )
        elif command == "SENDMSG":
            handle_sendmsg(conn, parts)
        elif command == "BROADCAST":
            handle_broadcast(conn, parts)
        elif command == "ACTIVE_STORE":
            handle_active_store(conn, parts)
        elif command == "ACTIVE_EXPIRE_TEMPLATE_IDS":
            handle_active_expire_template_ids(conn, parts)
        elif command == "ACTIVE_EXPIRE_TRIGGERED":
            handle_active_expire_triggered(conn, parts)
        elif command == "READY":
            handle_ready(conn, parts)
        elif command == "LIST_ENDPOINTS":
            handle_list_endpoints(conn)
        elif command == "LIST_SOUND_CARD_OUTPUTS":
            outputs = sound_card_alsa_outputs(probe=True)
            for output in outputs:
                volume, control = sound_card_alsa_volume(output)
                output["volume"] = volume
                output["volume_control"] = control
            conn.sendall(json.dumps({"ok": True, "outputs": outputs}, default=str).encode("utf-8") + b"\n")
        elif command == "LIST_SOUND_CARD_INPUTS":
            inputs = sound_card_inputs()
            for audio_input in inputs:
                volume, control = sound_card_alsa_input_volume(audio_input)
                audio_input["volume"] = volume
                audio_input["volume_control"] = control
            conn.sendall(json.dumps({"ok": True, "inputs": inputs}, default=str).encode("utf-8") + b"\n")
        elif command == "GET_SOUND_SYSTEM":
            conn.sendall(json.dumps({"ok": True, "enabled": sound_system_is_enabled(), "volume": sound_system_master_volume()}).encode("utf-8") + b"\n")
        elif command == "SET_SOUND_MASTER_VOLUME":
            if len(parts) != 2 or not parts[1].isdigit() or not 0 <= int(parts[1]) <= 100:
                conn.sendall(json.dumps({"ok": False, "error": "Choose a volume from 0 to 100."}).encode("utf-8") + b"\n")
            else:
                try:
                    volume = sound_system_set_master_volume(int(parts[1]))
                    conn.sendall(json.dumps({"ok": True, "volume": volume}).encode("utf-8") + b"\n")
                except Exception as exc:
                    conn.sendall(json.dumps({"ok": False, "error": str(exc)}).encode("utf-8") + b"\n")
        elif command == "DELETE_SOUND_CARD_ENDPOINTS":
            try:
                delete_sound_card_endpoints()
                conn.sendall(json.dumps({"ok": True}).encode("utf-8") + b"\n")
            except Exception as exc:
                conn.sendall(json.dumps({"ok": False, "error": str(exc)}).encode("utf-8") + b"\n")
        elif command == "SET_SOUND_CARD_VOLUME":
            if len(parts) != 3 or not parts[2].isdigit() or not 0 <= int(parts[2]) <= 100:
                conn.sendall(json.dumps({"ok": False, "error": "Choose a volume from 0 to 100."}).encode("utf-8") + b"\n")
            else:
                output = next((item for item in sound_card_alsa_outputs(probe=True) if item.get("token") == parts[1]), None)
                if output is None:
                    conn.sendall(json.dumps({"ok": False, "error": "The selected ALSA output is unavailable."}).encode("utf-8") + b"\n")
                else:
                    try:
                        volume = sound_card_set_alsa_volume(output, int(parts[2]))
                        conn.sendall(json.dumps({"ok": True, "volume": volume}).encode("utf-8") + b"\n")
                    except Exception as exc:
                        conn.sendall(json.dumps({"ok": False, "error": str(exc)}).encode("utf-8") + b"\n")
        elif command == "SET_SOUND_CARD_INPUT_VOLUME":
            if len(parts) != 3 or not parts[2].isdigit() or not 0 <= int(parts[2]) <= 100:
                conn.sendall(json.dumps({"ok": False, "error": "Choose a volume from 0 to 100."}).encode("utf-8") + b"\n")
            else:
                audio_input = next((item for item in sound_card_inputs() if item.get("token") == parts[1]), None)
                if audio_input is None:
                    conn.sendall(json.dumps({"ok": False, "error": "The selected ALSA input is unavailable."}).encode("utf-8") + b"\n")
                else:
                    try:
                        volume = sound_card_set_alsa_input_volume(audio_input, int(parts[2]))
                        conn.sendall(json.dumps({"ok": True, "volume": volume}).encode("utf-8") + b"\n")
                    except Exception as exc:
                        conn.sendall(json.dumps({"ok": False, "error": str(exc)}).encode("utf-8") + b"\n")
        elif command == "LIST_ENDPOINT_MODULES":
            handle_list_endpoint_modules(conn)
        elif command == "SYNC_ENDPOINT_MODULES":
            schedule_module_sync(package_changed=True)
            send_ipc_json(conn, {"ok": True})
        else:
            conn.sendall(b"ERROR\n")
    except Exception as exc:
        log(f"IPC connection handler error: {exc}")
        if len(parts) >= 4 and parts[0] in {"PREPARE", "PREPAREPCM", "PREPARELIVE", "PREPARELIVEPCM"}:
            with stream_states_lock:
                unfinished = parts[1] in stream_states
            if unfinished:
                finish_stream(parts[1], stopped=True)
    finally:
        conn.close()
