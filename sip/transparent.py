"""Routing profiles and recordings for transparent SIP trunks."""

import json
import ipaddress
import socket
import psutil
import re
import select
import struct
import threading
import time
import uuid
import wave
from collections import deque
from datetime import datetime
from pathlib import Path

from sip.video import start_relay
from sip.codec import (
    SIP_CODEC_PAYLOADS, _pcm16_to_ulaw_bytes, _ulaw_to_pcm16_bytes,
    decode_sip_rtp_payload, encode_sip_rtp_payload,
)
from broadcasts import (
    create_custom_broadcast, expand_message_variables, expire_any_message_rule_broadcasts,
    expire_message_rule_broadcasts,
)
from group_features import apply_all_recipients_policy
from srv import print_developer_log
from tts import decode_tts_token, encode_tts_token, join_audio_entries


PROFILE_TABLE = "sip-transparent-profiles"
RECORDING_TABLE = "sip-call-recordings"
CALL_DETAIL_TABLE = "sip-call-detail-records"
RECORDINGS_DIR = Path("/var/spool/openpagingserver/recordings/calls")
LABEL = "Transparent (Trunk-to-Trunk)"
UNKNOWN_CALL_SENDER = "Call monitor"
LEGACY_NUMBER_VARIABLES = {
    "origindn": "originnum", "origin_dn": "originnum",
    "targetdn": "targetnum", "target_dn": "targetnum",
    "translateddn": "translatednum", "translated_dn": "translatednum",
}


def ensure_schema(cursor):
    cursor.execute(
        f"CREATE TABLE IF NOT EXISTS `{PROFILE_TABLE}` ("
        "id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, name VARCHAR(255) NOT NULL, "
        "inbound_trunk INT NOT NULL, direct_media BOOLEAN NOT NULL DEFAULT 0, "
        "record_calls BOOLEAN NOT NULL DEFAULT 0, rules LONGTEXT NOT NULL, "
        "INDEX (inbound_trunk)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
    )
    cursor.execute(
        f"CREATE TABLE IF NOT EXISTS `{RECORDING_TABLE}` ("
        "id CHAR(32) NOT NULL PRIMARY KEY, source VARCHAR(100) NOT NULL, "
        "destination VARCHAR(100) NOT NULL, recorded_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "INDEX (recorded_at)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
    )
    cursor.execute(
        f"CREATE TABLE IF NOT EXISTS `{CALL_DETAIL_TABLE}` ("
        "id CHAR(32) NOT NULL PRIMARY KEY, sip_call_id VARCHAR(255) NOT NULL, "
        "direction VARCHAR(16) NOT NULL, source VARCHAR(255) NOT NULL, destination VARCHAR(255) NOT NULL, "
        "started_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, answered_at DATETIME NULL, ended_at DATETIME NULL, "
        "status VARCHAR(32) NOT NULL DEFAULT 'started', detail VARCHAR(255) NULL, recording_id CHAR(32) NULL, "
        "INDEX (started_at), INDEX (recording_id)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
    )


def start_call_detail_record(connect, sip_call_id, direction, source, destination):
    record_id = uuid.uuid4().hex
    try:
        connection = connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"INSERT INTO `{CALL_DETAIL_TABLE}` "
                    "(id, sip_call_id, direction, source, destination) VALUES (%s,%s,%s,%s,%s)",
                    (record_id, str(sip_call_id or "")[:255], str(direction or "")[:16],
                     str(source or "")[:255], str(destination or "")[:255]),
                )
            connection.commit()
        finally:
            connection.close()
    except Exception as exc:
        print_developer_log(f"Unable to log SIP call details: {exc}")
        return None
    return record_id


def update_call_detail_record(connect, record_id, *, status=None, answered=False, ended=False,
                              detail=None, recording_id=None):
    if not record_id:
        return
    updates = []
    values = []
    if status is not None:
        updates.append("status=%s")
        values.append(str(status)[:32])
    if answered:
        updates.append("answered_at=COALESCE(answered_at,CURRENT_TIMESTAMP)")
    if ended:
        updates.append("ended_at=CURRENT_TIMESTAMP")
    if detail is not None:
        updates.append("detail=%s")
        values.append(str(detail)[:255])
    if recording_id is not None:
        updates.append("recording_id=%s")
        values.append(str(recording_id)[:32])
    if not updates:
        return
    values.append(record_id)
    try:
        connection = connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"UPDATE `{CALL_DETAIL_TABLE}` SET {', '.join(updates)} WHERE id=%s",
                    tuple(values),
                )
            connection.commit()
        finally:
            connection.close()
    except Exception as exc:
        print_developer_log(f"Unable to update SIP call details: {exc}")


def decode_rules(value):
    try:
        rules = json.loads(value)
    except (TypeError, ValueError):
        return []
    return [rule for rule in rules if isinstance(rule, dict)] if isinstance(rules, list) else []


def dial_string(value):
    value = str(value or "").strip()
    return value if re.fullmatch(r"[+0-9*#]{1,100}", value) else ""


def match_rule(rules, source, destination):
    for rule in rules:
        if rule.get("match") and rule["match"] != source:
            continue
        target = rule.get("target") or ""
        if not target or (destination.startswith(target) if rule.get("target_type") == "prefix" else target == destination):
            return rule
    return None


def normalize_call_number_variables(text):
    text = str(text or "")
    for previous, current in LEGACY_NUMBER_VARIABLES.items():
        text = text.replace("${" + previous + "}", "${" + current + "}")
    return text


def custom_message_values(message, profile_name, source, target, destination):
    """Resolve the call's numbers before standard broadcast variable expansion."""
    numbers = {
        "originnum": source, "origin_num": source,
        "targetnum": target, "target_num": target,
        "translatednum": destination, "translated_num": destination,
    }

    def expand(text, speak_digits=False):
        text = normalize_call_number_variables(text)
        for key, value in numbers.items():
            text = text.replace("${" + key + "}", " ".join(value) if speak_digits else value)
        return text

    audio = []
    for entry in message.get("audio") or []:
        tts = decode_tts_token(entry)
        if tts:
            tts["text"] = expand(tts.get("text"), speak_digits=True)
            if not tts["text"].strip():
                continue
            entry = encode_tts_token(tts)
        audio.append(entry)
    values = {
        key: message.get(key) or ""
        for key in ("color", "icon", "image", "font", "priority", "vendor_specific")
    }
    values.update(
        name=expand(message.get("name")) or profile_name,
        shortmessage=expand(message.get("shortmessage")),
        longmessage=expand(message.get("longmessage")),
        audio=join_audio_entries(audio),
        expires=message.get("expires") or "manual",
        sender=source or UNKNOWN_CALL_SENDER,
        sender_cid=source,
        sender_username=source or UNKNOWN_CALL_SENDER,
    )
    visual = any(values[key] for key in ("shortmessage", "longmessage", "image"))
    values["type"] = "text+audio" if audio and visual else ("audio" if audio else "text")
    return values


def send_custom_rule_broadcast(connect, message, recipients, profile_name, source, target, destination):
    try:
        values = custom_message_values(message, profile_name, source, target, destination)
        connection = connect()
        try:
            with connection.cursor() as cursor:
                groups, _ = apply_all_recipients_policy(".".join(str(group) for group in recipients), cursor=cursor)
                if not groups:
                    return
                values["issued"] = datetime.now()
                values["name"] = expand_message_variables(
                    values["name"], cursor, sender=values["sender"], sender_context=values, now=values["issued"],
                )[:255]
                broadcast_id, expiration = create_custom_broadcast(cursor, values, groups=groups)
                if values["priority"].lower() != "emergency":
                    expire_message_rule_broadcasts(cursor, expiration, exclude_broadcast_ids=[broadcast_id], trigger_groups=groups)
                    expire_any_message_rule_broadcasts(cursor, [broadcast_id], trigger_groups=groups)
            connection.commit()
        finally:
            connection.close()
    except Exception as exc:
        print_developer_log(f"Unable to send transparent SIP rule broadcast: {exc}")


def local_media_path(first, second, allow_cross):
    try:
        peers = [ipaddress.IPv4Address(ip) for ip in (first, second)]
        blocks = [ipaddress.IPv4Network(prefix) for prefix in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
        if not all(any(ip in block for block in blocks) for ip in peers):
            return False
        interfaces = psutil.net_if_addrs()
        stats = psutil.net_if_stats()
        networks = set()
        for name, addresses in interfaces.items():
            if name not in stats or not stats[name].isup:
                continue
            for addr in addresses:
                if addr.family != socket.AF_INET or not addr.netmask or addr.ptp:
                    continue
                net = ipaddress.IPv4Network((addr.address, addr.netmask), strict=False)
                if any(net.subnet_of(block) for block in blocks):
                    networks.add(net)
        paths = [{net for net in networks if ip in net and ip not in (net.network_address, net.broadcast_address)}
                 for ip in peers]
        return bool(paths[0] & paths[1]) or (allow_cross and all(paths))
    except (OSError, ValueError, TypeError, psutil.Error):
        return False


def read_rtp(packet):
    if len(packet) < 12 or packet[0] >> 6 != 2 or 192 <= packet[1] <= 223:
        return None, b""
    offset = 12 + 4 * (packet[0] & 15)
    if packet[0] & 16:
        if len(packet) < offset + 4:
            return None, b""
        offset += 4 + 4 * int.from_bytes(packet[offset + 2:offset + 4], "big")
    end = len(packet) - (packet[-1] if packet[0] & 32 else 0)
    return packet[1] & 127, packet[offset:end]


def mix_tone(frame, tone):
    voice = struct.unpack("<160h", _ulaw_to_pcm16_bytes(frame))
    signal = struct.unpack("<160h", _ulaw_to_pcm16_bytes(tone))
    pcm = struct.pack("<160h", *(max(-32768, min(32767, a + b)) for a, b in zip(voice, signal)))
    return _pcm16_to_ulaw_bytes(pcm)


class CallRecorder:
    def __init__(self, connect, source, destination, call_detail_record_id=None):
        self.connect = connect
        self.source = source
        self.destination = destination
        self.call_detail_record_id = call_detail_record_id
        self.id = uuid.uuid4().hex
        RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
        self.path = RECORDINGS_DIR / f".{self.id}.wav"
        self.file = wave.open(str(self.path), "wb")
        self.file.setparams((2, 2, 8000, 0, "NONE", "not compressed"))
        self.frames = 0

    def write(self, caller, callee):
        left = struct.unpack("<160h", _ulaw_to_pcm16_bytes(caller))
        right = struct.unpack("<160h", _ulaw_to_pcm16_bytes(callee))
        self.file.writeframesraw(struct.pack("<320h", *(sample for pair in zip(left, right) for sample in pair)))
        self.frames += 1

    def close(self):
        try:
            self.file.close()
            if not self.frames:
                return
            final = RECORDINGS_DIR / f"{self.id}.wav"
            self.path.rename(final)
            try:
                connection = self.connect()
                try:
                    with connection.cursor() as cursor:
                        cursor.execute(
                            f"INSERT INTO `{RECORDING_TABLE}` (id, source, destination) VALUES (%s,%s,%s)",
                            (self.id, self.source, self.destination),
                        )
                        if self.call_detail_record_id:
                            cursor.execute(
                                f"UPDATE `{CALL_DETAIL_TABLE}` SET recording_id=%s WHERE id=%s",
                                (self.id, self.call_detail_record_id),
                            )
                    connection.commit()
                finally:
                    connection.close()
            except Exception:
                final.unlink(missing_ok=True)
                raise
        finally:
            self.path.unlink(missing_ok=True)


class MediaLeg:
    def __init__(self, sock, ip, port, codec, payload_type, signaling_ip):
        self.socket = sock
        self.peer = (ip, port)
        self.signaled_peer = self.peer
        self.signaling_ip = signaling_ip
        self.codec = codec
        self.payload_type = payload_type
        self.sequence, self.timestamp, self.ssrc = struct.unpack("!HII", uuid.uuid4().bytes[:10])
        self.decoder = None
        self.encoder = None
        self.partial = bytearray()
        self.frames = deque(maxlen=12)
        self.accepts_audio = True
        self.provides_audio = True

    def receive(self, decode=True):
        packet, peer = self.socket.recvfrom(8192)
        if peer[0] not in {self.peer[0], self.signaling_ip}:
            return None, None
        payload_type, payload = read_rtp(packet)
        if payload_type == self.payload_type and payload:
            self.peer = peer
            if decode:
                audio, self.decoder = decode_sip_rtp_payload(self.codec, payload, decoder_state=self.decoder)
                self.partial.extend(audio)
                while len(self.partial) >= 160:
                    self.frames.append(bytes(self.partial[:160]))
                    del self.partial[:160]
            return packet, payload_type
        elif payload_type == 101 and len(payload) == 4:
            return packet, payload_type
        return None, None

    def relay(self, packet, payload_type):
        if packet[1] & 127 != payload_type:
            packet = packet[:1] + bytes([(packet[1] & 128) | payload_type]) + packet[2:]
        self.socket.sendto(packet, self.peer)

    def send(self, frame):
        encoded, self.encoder = encode_sip_rtp_payload(self.codec, frame, encoder_state=self.encoder)
        if encoded:
            header = struct.pack("!BBHII", 0x80, self.payload_type, self.sequence, self.timestamp, self.ssrc)
            self.socket.sendto(header + encoded, self.peer)
            self.sequence = (self.sequence + 1) & 65535
            self.timestamp = (self.timestamp + SIP_CODEC_PAYLOADS[self.codec]["samples_per_frame"]) & 0xffffffff

    def close(self):
        for codec in (self.decoder, self.encoder):
            close = getattr(codec, "close", None)
            if close:
                close()


def relay_early_media(inbound, outbound, stopped):
    """Relay far-end audio while the inbound dialog is still provisional."""
    same_codec = inbound.codec == outbound.codec
    try:
        outbound.send(b"\xff" * 160)
        while not stopped.is_set():
            ready, _, _ = select.select([inbound.socket, outbound.socket], [], [], .04)
            if inbound.socket in ready:
                inbound.receive(decode=False)
            if outbound.socket in ready:
                packet, payload_type = outbound.receive(decode=not same_codec)
                if payload_type == outbound.payload_type:
                    if same_codec:
                        inbound.relay(packet, inbound.payload_type)
                    else:
                        while outbound.frames:
                            inbound.send(outbound.frames.popleft())
    except (OSError, ValueError):
        if not stopped.is_set():
            print_developer_log("Transparent SIP early media relay stopped.")


class TransparentSession:
    def __init__(self, server, call_id, outbound, inbound_socket, legs, recording, tone_enabled):
        self.server = server
        self.call_id = call_id
        self.outbound = outbound
        self.socket = inbound_socket
        self.legs = legs
        self.video_leg = None
        self.recording = recording
        self.tone_enabled = tone_enabled
        self.stopped = threading.Event()
        self.thread = None
        self.answer_timer = None
        self.media_lock = threading.Lock()
        self.reinvite_lock = threading.Lock()
        self.reinvite_responses = {}
        self.active_reinvite = None
        self.pending_sdp_answers = {}
        self.sdp_versions = [1, 1]

    def update_leg(self, index, peer, codec, payload_type, direction):
        with self.media_lock:
            previous = self.legs[index]
            peer = peer or previous.signaled_peer
            if (peer, codec, payload_type) != (previous.signaled_peer, previous.codec, previous.payload_type):
                leg = MediaLeg(previous.socket, *peer, codec, payload_type, previous.signaling_ip)
                self.legs[index] = leg
                previous.close()
            else:
                leg = previous
            leg.accepts_audio = direction in {"sendrecv", "recvonly"}
            leg.provides_audio = direction in {"sendrecv", "sendonly"}
            if not leg.provides_audio:
                leg.frames.clear()
                leg.partial.clear()

    def start(self):
        if not self.stopped.is_set() and self.thread is None:
            if self.answer_timer is not None:
                self.answer_timer.cancel()
            if self.video_leg and self.outbound.video_leg:
                start_relay(self.stopped, lambda: [self.video_leg, self.outbound.video_leg] if self.legs else [])
            self.thread = threading.Thread(target=self.run, daemon=True)
            self.thread.start()

    def stop(self):
        if not self.stopped.is_set():
            self.stopped.set()
            if self.answer_timer is not None:
                self.answer_timer.cancel()
            self.socket.close()
            if self.video_leg:
                self.video_leg.close()
            self.server.finish_outbound_call(self.outbound.call_id)
            if self.thread is None and self.recording is not None:
                self.recording.close()

    def run(self):
        from sip.triggers.paging import RECORDING_TONE_FRAMES, RECORDING_TONE_INTERVAL

        now = time.monotonic()
        next_frame = now
        next_tone = now + .5
        tone_index = len(RECORDING_TONE_FRAMES)
        try:
            while not self.stopped.is_set() and not self.server.outbound_call_finished(self.outbound):
                with self.media_lock:
                    legs = tuple(self.legs)
                if not legs:
                    self.stopped.wait(.1)
                    continue
                first, second = legs
                relay_audio = first.codec == second.codec and not (self.recording and self.tone_enabled)
                packet_only = relay_audio and self.recording is None
                wait = .1 if packet_only else max(0, next_frame - time.monotonic())
                ready, _, _ = select.select([first.socket, second.socket], [], [], wait)
                with self.media_lock:
                    if legs != tuple(self.legs):
                        continue
                    for source, destination in ((first, second), (second, first)):
                        if source.socket not in ready:
                            continue
                        packet, payload_type = source.receive(decode=not packet_only and source.provides_audio)
                        if packet and source.provides_audio and destination.accepts_audio:
                            if payload_type == 101:
                                destination.relay(packet, 101)
                            elif relay_audio:
                                destination.relay(packet, destination.payload_type)
                    if packet_only:
                        continue
                    now = time.monotonic()
                    if now < next_frame:
                        continue
                    next_frame = max(next_frame + .02, now)
                    silence = b"\xff" * 160
                    caller, callee = (leg.frames.popleft() if leg.frames else silence for leg in legs)
                    if self.recording is not None:
                        try:
                            self.recording.write(caller, callee)
                        except OSError:
                            print_developer_log("Unable to write transparent SIP call recording.")
                            self.recording.frames = 0
                            self.recording.close()
                            self.recording = None
                        if self.recording is not None and self.tone_enabled and now >= next_tone:
                            tone_index = 0
                            next_tone = now + RECORDING_TONE_INTERVAL
                    if self.recording is not None and tone_index < len(RECORDING_TONE_FRAMES):
                        tone = RECORDING_TONE_FRAMES[tone_index]
                        caller, callee = mix_tone(caller, tone), mix_tone(callee, tone)
                        tone_index += 1
                    if not relay_audio:
                        if second.accepts_audio:
                            second.send(caller)
                        if first.accepts_audio:
                            first.send(callee)
        except (OSError, ValueError):
            if not self.stopped.is_set() and not self.server.outbound_call_finished(self.outbound):
                print_developer_log("Transparent SIP media bridge failed.")
        finally:
            try:
                self.server.finish_call(self.call_id)
            finally:
                for leg in self.legs:
                    leg.close()
                if self.recording is not None:
                    try:
                        self.recording.close()
                    except Exception as exc:
                        print_developer_log(f"Unable to save transparent SIP call recording: {exc}")
