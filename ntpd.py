"""Serve the host's clock to NTP clients on selected local interfaces."""

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import ipaddress
import json
import logging
import math
import selectors
import socket
import struct
from threading import Event, Lock, Thread
import time

try:
    import psutil
except (ImportError, OSError):
    psutil = None

from srv.system_clock import ClockError, host_clock, run_clock_command


SETTING = "ntp_server"
HEADER = struct.Struct("!BBbbiI4sQQQQ")
NTP_EPOCH = 2_208_988_800
NANOSECONDS = 1_000_000_000
PRECISION = max(-30, min(0, math.ceil(math.log2(time.get_clock_info("time").resolution))))
LOGGER = logging.getLogger(__name__)
LEAP = {"Normal": 0, "Insert second": 1, "Delete second": 2}


@dataclass(frozen=True)
class Configuration:
    enabled: bool = True
    port: int = 123
    interfaces: tuple[str, ...] | None = None
    allow_local_clock: bool = False

    @classmethod
    def from_value(cls, value):
        if not value:
            return cls()
        data = json.loads(value)
        interfaces = data["interfaces"]
        return cls(data["enabled"], data["port"], tuple(interfaces) if interfaces is not None else None,
                   data["allow_local_clock"])

    def to_value(self):
        return json.dumps(vars(self), ensure_ascii=False)


@dataclass(frozen=True)
class Reference:
    label: str
    leap: int = 3
    stratum: int = 16
    identifier: bytes = b"\x00" * 4
    timestamp_ns: int = 0
    delay: float = 0.0
    dispersion: float = 0.0


UNSYNCHRONIZED = Reference("Unsynchronized")
LOCAL = Reference("Local system clock", 0, 10, b"LOCL", dispersion=0.5)


def available():
    return psutil is not None


def interface_addresses():
    if not available():
        return {}
    statuses = psutil.net_if_stats()
    interfaces = {}
    for name, records in psutil.net_if_addrs().items():
        addresses = []
        if name in statuses and statuses[name].isup:
            for record in records:
                if record.family not in (socket.AF_INET, socket.AF_INET6):
                    continue
                address, _, zone = record.address.partition("%")
                ip = ipaddress.ip_address(address)
                if ip.is_unspecified or ip.is_multicast:
                    continue
                scope = 0
                if ip.version == 6 and ip.is_link_local:
                    try:
                        scope = int(zone) if zone.isdecimal() else socket.if_nametoindex(zone or name)
                    except OSError:
                        continue
                addresses.append((record.family, address, scope))
        interfaces[name] = tuple(addresses)
    return interfaces


def reference_id(address):
    ip = ipaddress.ip_address(address)
    if ip.version == 4:
        return ip.packed
    return hashlib.md5(ip.packed, usedforsecurity=False).digest()[:4]


def timesyncd_reference():
    manager = ("org.freedesktop.timesync1", "/org/freedesktop/timesync1", "org.freedesktop.timesync1.Manager")
    try:
        sample = run_clock_command("busctl", "get-property", *manager, "NTPMessage").split()
        address = run_clock_command("busctl", "get-property", *manager, "ServerAddress").split()
        if sample[0] != "(uuuuittayttttbtt)" or sample[8] != "4" or address[0] != "(iay)":
            return None
        leap, _, mode, upstream_stratum, _, delay, dispersion = map(int, sample[1:8])
        if mode != 4 or leap not in (0, 1, 2) or not 1 <= upstream_stratum <= 14:
            return None
        origin, receive, transmit, destination = map(int, sample[13:17])
        if sample[17] != "false" or destination <= 0:
            return None
        total_delay = delay + max(0, (destination - origin) - (transmit - receive))
        identifier = reference_id(bytes(map(int, address[3:])))
        return Reference("systemd-timesyncd", leap, upstream_stratum + 1, identifier,
                         destination * 1000, total_delay / 1e6, dispersion / 1e6)
    except (ClockError, ValueError, IndexError):
        return None


def chrony_reference():
    try:
        fields = run_clock_command("chronyc", "-n", "-c", "tracking").split(",")
        stratum = int(fields[2])
        leap = LEAP[fields[13]]
        timestamp = int(float(fields[3]) * NANOSECONDS)
        delay, dispersion = map(float, fields[10:12])
        if not (1 <= stratum <= 15 and timestamp > 0 and math.isfinite(delay) and math.isfinite(dispersion)):
            return None
        return Reference("chrony", leap, stratum, bytes.fromhex(fields[0]).rjust(4, b"\x00"),
                         timestamp, delay, dispersion)
    except (ClockError, ValueError, IndexError, KeyError, OverflowError):
        return None


def clock_reference(configuration):
    state = host_clock()
    if state.get("NTP") == "no":
        return LOCAL
    if state.get("NTPSynchronized") == "yes":
        reference = timesyncd_reference() or chrony_reference()
        if reference:
            return reference
    elif not state:
        reference = chrony_reference()
        if reference:
            return reference

    return LOCAL if configuration.allow_local_clock else UNSYNCHRONIZED


def ntp_timestamp(unix_ns):
    seconds, fraction = divmod(unix_ns, NANOSECONDS)
    return (((seconds + NTP_EPOCH) & 0xffffffff) << 32) | ((fraction << 32) // NANOSECONDS)


def request_fields(packet):
    if len(packet) != HEADER.size:
        return None
    flags, _, poll, _, _, _, _, _, _, _, transmit = HEADER.unpack(packet)
    version = (flags >> 3) & 7
    if flags & 7 != 3 or version not in (3, 4) or not transmit:
        return None
    return version, max(4, min(17, poll)), transmit


def make_reply(fields, reference, received_ns, transmit_ns):
    version, poll, origin = fields
    timestamp = reference.timestamp_ns
    dispersion = reference.dispersion
    if reference is LOCAL:
        timestamp = received_ns
    elif reference.leap != 3:
        dispersion += max(0, (transmit_ns - timestamp) / NANOSECONDS) * 0.000015

    return HEADER.pack(
        (reference.leap << 6) | (version << 3) | 4, reference.stratum, poll, PRECISION,
        max(-(1 << 31), min((1 << 31) - 1, round(reference.delay * 65536))),
        max(0, min(0xffffffff, round(dispersion * 65536))), reference.identifier,
        ntp_timestamp(timestamp) if timestamp else 0, origin,
        ntp_timestamp(received_ns), ntp_timestamp(transmit_ns),
    )


class ClientRateLimit:
    """Allow bursts for client startup, with bounded memory and a global budget."""

    def __init__(self):
        self.clients = OrderedDict()
        self.global_tokens = 512
        self.global_updated = time.monotonic()

    def allow(self, address):
        now = time.monotonic()
        self.global_tokens = min(512, self.global_tokens + (now - self.global_updated) * 512)
        self.global_updated = now
        if self.global_tokens < 1:
            return False
        tokens, updated = self.clients.pop(address, (8, now))
        tokens = min(8, tokens + (now - updated) * 2)
        allowed = tokens >= 1
        self.clients[address] = (tokens - int(allowed), now)
        if len(self.clients) > 4096:
            self.clients.popitem(last=False)
        self.global_tokens -= int(allowed)
        return allowed


class NTPServer:
    def __init__(self):
        self.refresh_requested = Event()
        self.start_lock = Lock()
        self.thread = None
        self.snapshot = (Configuration(enabled=False), {}, UNSYNCHRONIZED, "", 0.0)
        self.status = ("Starting", (), ())

    def start(self, connect):
        if not available():
            return None
        with self.start_lock:
            if self.thread is None:
                Thread(target=self.refresh, args=(connect,), name="ntp-settings", daemon=True).start()
                self.thread = Thread(target=self.serve, name="ntp-server", daemon=True)
                self.thread.start()
            return self.thread

    def refresh(self, connect):
        configuration = Configuration(enabled=False)
        while True:
            error = ""
            try:
                connection = connect()
                try:
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT value FROM systemsettings WHERE parameter=%s", (SETTING,))
                        row = cursor.fetchone()
                finally:
                    connection.close()
                configuration = Configuration.from_value(row["value"] if row else None)
            except Exception:
                error = "Could not read NTP server settings from the database."
                if self.snapshot[3] != error:
                    LOGGER.exception(error)
            try:
                addresses = interface_addresses() if configuration.enabled else {}
            except (OSError, ValueError):
                addresses = {}
                error = "Could not read local network interfaces."
            reference = clock_reference(configuration) if configuration.enabled else UNSYNCHRONIZED
            self.snapshot = (configuration, addresses, reference, error, time.monotonic())
            self.refresh_requested.wait(5)
            self.refresh_requested.clear()

    def serve(self):
        rate_limit = ClientRateLimit()
        sockets = {}
        with selectors.DefaultSelector() as selector:
            previous = None
            reference = UNSYNCHRONIZED
            observed = 0
            while True:
                snapshot = self.snapshot
                if snapshot is not previous:
                    config, addresses, reference, error, observed = snapshot
                    self.rebind(selector, sockets, config, addresses, reference, error)
                    previous = snapshot
                if not sockets:
                    time.sleep(0.25)
                    continue
                for key, _ in selector.select(timeout=0.25):
                    try:
                        packet, client = key.fileobj.recvfrom(512)
                        received = time.time_ns()
                        fields = request_fields(packet)
                        if fields and rate_limit.allow(client[0]):
                            source = reference if time.monotonic() - observed < 30 else UNSYNCHRONIZED
                            key.fileobj.sendto(make_reply(fields, source, received, time.time_ns()), client)
                    except OSError:
                        continue

    def rebind(self, selector, sockets, config, addresses, reference, error):
        names = addresses if config.interfaces is None else config.interfaces
        desired = {
            (name, family, address, scope, config.port)
            for name in names if config.enabled
            for family, address, scope in addresses.get(name, ())
        }
        for endpoint in sockets.keys() - desired:
            listener = sockets.pop(endpoint)
            selector.unregister(listener)
            listener.close()

        errors = [error] if error else []
        if config.enabled and config.interfaces is not None:
            errors.extend(f"{name} has no active IP address." for name in names if not addresses.get(name))
        for endpoint in sorted(desired - sockets.keys()):
            name, family, address, scope, port = endpoint
            listener = None
            try:
                listener = socket.socket(family, socket.SOCK_DGRAM)
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                if hasattr(socket, "SO_BINDTODEVICE"):
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, name.encode() + b"\x00")
                if family == socket.AF_INET6:
                    listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    listener.bind((address, port, 0, scope))
                else:
                    listener.bind((address, port))
                listener.setblocking(False)
                selector.register(listener, selectors.EVENT_READ)
            except OSError as exc:
                if listener is not None:
                    listener.close()
                errors.append(f"{name} ({address}): {exc}")
            else:
                sockets[endpoint] = listener
        label = "Disabled"
        if config.enabled:
            label = f"{reference.label} (stratum {reference.stratum})" if sockets else "No active listeners"
        bindings = tuple(
            f"{name}: {address}:{port}" if family == socket.AF_INET else f"{name}: [{address}]:{port}"
            for name, family, address, _, port in sorted(sockets)
        )
        status = (label, bindings, tuple(errors))
        if status != self.status:
            for message in errors:
                LOGGER.warning("NTP server: %s", message)
            self.status = status


server = NTPServer()


def main():
    from webd import db

    logging.basicConfig(level=logging.INFO)
    thread = server.start(db)
    if thread is None:
        return
    try:
        thread.join()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

