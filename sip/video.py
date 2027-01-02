import ipaddress
import select
import socket
import threading
from dataclasses import dataclass, replace

CODECS = {
    "H264": "H.264",
    "VP8": "VP8",
    "H263": "H.263",
    "H263-1998": "H.263+",
    "MP4V-ES": "MPEG-4",
    "H265": "H.265",
}
FILE_FORMATS = {
    ".mp4": "mov", ".m4v": "mov", ".mov": "mov",
    ".webm": "matroska", ".mkv": "matroska", ".avi": "avi",
}
ATA_KINDS = {"ata", "consoleata"}
DIRECTIONS = {
    "sendrecv": (True, True), "sendonly": (True, False),
    "recvonly": (False, True), "inactive": (False, False),
}


def codec_order(value):
    return list(dict.fromkeys([*(name for name in str(value or "").split(",") if name in CODECS), *CODECS]))


def enabled_codecs(value):
    return {"H264"} if value is None else set(str(value).split(",")) & CODECS.keys()


@dataclass(frozen=True)
class Format:
    codec: str
    payload: int
    fmtp: str = ""

    def parameter(self, name, default="0"):
        for item in self.fmtp.split(";"):
            key, _, value = item.strip().partition("=")
            if key.lower() == name:
                return value
        return default

    def compatible(self, other):
        if self.codec != other.codec:
            return False
        if self.codec == "H264":
            return (
                self.parameter("packetization-mode") == other.parameter("packetization-mode")
                and self.parameter("profile-level-id", "42e01f")[:4].lower()
                == other.parameter("profile-level-id", "42e01f")[:4].lower()
            )
        if self.codec == "H265":
            return self.parameter("profile-id", "1") == other.parameter("profile-id", "1")
        if self.codec == "MP4V-ES":
            return self.parameter("profile-level-id", "1") == other.parameter("profile-level-id", "1")
        return True


@dataclass(frozen=True)
class Media:
    ip: str
    port: int
    formats: tuple
    sends: bool = True
    receives: bool = True
    rtcp: int = 0
    profile: str = "RTP/AVP"

    def answer(self, ip, port, formats, sends, receives):
        direction = (self.receives and sends, self.sends and receives)
        if not formats or not any(direction):
            return None
        return Media(ip, port, tuple(formats), *direction, profile=self.profile)


def preferences(server):
    enabled = enabled_codecs(server.read_setting("sip_video_codecs_enabled"))
    return [codec for codec in codec_order(server.read_setting("sip_video_codecs_order")) if codec in enabled]


def read_media(server, body, source, codecs, nat_mode=None):
    ip = source
    direction = "sendrecv"
    in_video = False
    in_media = False
    port = 0
    profile = "RTP/AVP"
    rtcp = 0
    payloads = []
    maps = {34: "H263"}
    parameters = {}
    for raw in body.splitlines():
        line = raw.strip()
        if line.startswith("m="):
            if in_video:
                break
            in_media = True
            fields = line.split()
            if fields[0] != "m=video":
                continue
            in_video = True
            if len(fields) < 4 or fields[2] not in {"RTP/AVP", "RTP/AVPF"}:
                return None
            profile = fields[2]
            if not fields[1].isdigit() or len(fields[1]) > 5:
                return None
            port = int(fields[1])
            payloads = [int(field) for field in fields[3:] if field.isdigit() and len(field) <= 3]
        elif not in_media or in_video:
            if line.startswith("c=IN IP4 "):
                ip = line[9:].strip()
            elif line[2:] in DIRECTIONS and line.startswith("a="):
                direction = line[2:]
            elif in_video and line.startswith("a=rtcp:"):
                value = line[7:].split()
                if value and value[0].isdigit() and len(value[0]) <= 5:
                    rtcp = int(value[0])
            elif in_video and line.startswith(("a=rtpmap:", "a=fmtp:")):
                key, _, value = line[2:].partition(":")
                payload, _, value = value.partition(" ")
                if not payload.isdigit() or len(payload) > 3:
                    continue
                if key == "fmtp":
                    parameters[int(payload)] = value
                else:
                    name, _, clock = value.upper().partition("/")
                    maps[int(payload)] = name if clock == "90000" else ""
    if not 0 < port < 65535 or ip == "0.0.0.0":
        return None
    ip = server.normalize_sdp_media_ip(ip, source, nat_mode=nat_mode)
    try:
        if ipaddress.IPv4Address(ip).is_multicast:
            return None
    except ValueError:
        return None
    formats = tuple(
        Format(codec, payload, parameters.get(payload, ""))
        for codec in codecs for payload in dict.fromkeys(payloads)
        if payload in range(128) and maps.get(payload) == codec
    )
    return Media(ip, port, formats, *DIRECTIONS[direction], rtcp if 0 < rtcp < 65536 else port + 1, profile) if formats else None


def sdp(media):
    formats = " ".join(str(item.payload) for item in media.formats)
    direction = next(name for name, flags in DIRECTIONS.items() if flags == (media.sends, media.receives))
    lines = [f"m=video {media.port} {media.profile} {formats}", f"c=IN IP4 {media.ip}", f"a={direction}"]
    if media.rtcp and media.rtcp != media.port + 1:
        lines.append(f"a=rtcp:{media.rtcp}")
    for item in media.formats:
        lines.append(f"a=rtpmap:{item.payload} {item.codec}/90000")
        if item.fmtp:
            lines.append(f"a=fmtp:{item.payload} {item.fmtp}")
    return "\r\n".join(lines) + "\r\n"


class Leg:
    def __init__(self, server, address):
        self.socket, self.control = server.bind_rtp_socket(with_rtcp=True)
        try:
            self.ip, self.port = address(self.socket)
        except BaseException:
            self.close()
            raise
        self.remote = None
        self.rtp_peer = None
        self.rtcp_peer = None

    def set_remote(self, media):
        if media != self.remote:
            self.rtp_peer = None
            self.rtcp_peer = None
        self.remote = media

    def close(self):
        self.socket.close()
        self.control.close()

    def forward(self, source, destinations, control):
        packet, sender = source.recvfrom(65535)
        remote = self.remote
        if not remote or sender[0] != remote.ip or len(packet) < (4 if control else 12) or packet[0] >> 6 != 2:
            return
        if control:
            if not 192 <= packet[1] <= 223:
                return
            self.rtcp_peer = sender
        else:
            if not remote.sends:
                return
            payload = packet[1] & 127
            offered = next((item for item in remote.formats if item.payload == payload), None)
            if offered is None:
                return
            self.rtp_peer = sender
        for destination in destinations:
            media = destination.remote
            if destination is self or not media:
                continue
            try:
                if control:
                    destination.control.sendto(packet, destination.rtcp_peer or (media.ip, media.rtcp))
                elif media.receives:
                    mapped = next((item for item in media.formats if item.compatible(offered)), None)
                    if mapped:
                        data = packet[:1] + bytes([(packet[1] & 128) | mapped.payload]) + packet[2:]
                        destination.socket.sendto(data, destination.rtp_peer or (media.ip, media.port))
            except OSError:
                continue


def relay(stop, legs):
    while not stop.is_set():
        active = [leg for leg in legs() if leg and leg.remote and leg.socket.fileno() != -1]
        sockets = {sock: (leg, control) for leg in active
                   for sock, control in ((leg.socket, False), (leg.control, True))}
        if not sockets:
            stop.wait(.05)
            continue
        try:
            ready, _, _ = select.select(sockets, [], [], .05)
            for sock in ready:
                leg, control = sockets[sock]
                leg.forward(sock, active, control)
        except (OSError, ValueError):
            stop.wait(.02)


def start_relay(stop, legs):
    threading.Thread(target=relay, args=(stop, legs), daemon=True).start()


def answer_bridge(incoming, peers, ip, port, require_both):
    peers = [peer for peer in peers if peer and (not require_both or incoming.sends and peer.sends)]
    for item in incoming.formats:
        matches = [peer for peer in peers if any(item.compatible(other) for other in peer.formats)]
        answer = incoming.answer(ip, port, [item], any(peer.sends for peer in matches), any(peer.receives for peer in matches))
        if answer:
            return answer
    return None


def accept_answer(offer, remote):
    if not remote:
        return None
    item = next((item for item in remote.formats if any(
        item.payload == offered.payload and item.compatible(offered) for offered in offer.formats
    )), None)
    answer = remote.answer(remote.ip, remote.port, [item], offer.sends, offer.receives) if item else None
    return restrict(remote, answer)


def local_offer(leg):
    remote = leg.remote if leg else None
    if remote:
        return Media(leg.ip, leg.port, remote.formats, remote.receives, remote.sends, profile=remote.profile)
    return None


def reject(body):
    for line in body.splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[0] == "m=video":
            return " ".join([fields[0], "0", *fields[2:]]) + "\r\n"
    return ""


def restrict(media, answer):
    return replace(media, formats=answer.formats, sends=answer.receives, receives=answer.sends) if answer else None
