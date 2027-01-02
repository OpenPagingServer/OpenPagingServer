import select
import threading
import time
from array import array
from collections import deque

from sip import moh, video
from sip.codec import decode_sip_rtp_payload, _ulaw_to_pcm16_bytes, _pcm16_to_ulaw_bytes
from srv import print_developer_log

SILENCE = b"\xff" * 160


AUTO_METHODS = {
    "combined": (("Alert-Info", "<sip:intercom>;info=alert-autoanswer"),
                 ("Call-Info", "<sip:intercom>;answer-after=0"), ("P-Auto-Answer", "normal")),
    "alert_call": (("Alert-Info", "<sip:intercom>;info=alert-autoanswer"), ("Call-Info", "<sip:intercom>;answer-after=0")),
    "alert": (("Alert-Info", "<sip:intercom>;info=alert-autoanswer"),),
    "auto": (("Alert-Info", "Auto Answer"),),
    "auto_dash": (("Alert-Info", "Auto-Answer"),),
    "intercom": (("Alert-Info", "Intercom"),),
    "ring": (("Alert-Info", "Ring Answer"),),
    "info": (("Alert-Info", "<sip:intercom>;info=intercom"),),
    "delay": (("Alert-Info", "<sip:intercom>;answer-after=0"),),
    "call": (("Call-Info", "<sip:intercom>;answer-after=0"),),
    "call_one": (("Call-Info", "<sip:intercom>;answer-after=1"),),
    "answer": (("Call-Info", "answer-after=0"),),
    "normal": (("P-Auto-Answer", "normal"),),
    "true": (("P-Auto-Answer", "true"),),
    "mode": (("Answer-Mode", "Auto"),),
    "required": (("Answer-Mode", "Auto;require"),),
}


def speaker_headers(method, mute):
    headers = dict(AUTO_METHODS.get(method, ()))
    if mute:
        for name in ("Call-Info", "Alert-Info"):
            headers[name] = headers.get(name, "<sip:intercom>") + ";mute=true"
    return [{"name": name, "value": value} for name, value in headers.items()]


def receive(call):
    sock = call.rtp_socket
    for _ in range(8):
        if not select.select([sock], [], [], 0)[0]:
            return
        packet, peer = sock.recvfrom(8192)
        if len(packet) <= 12 or packet[0] >> 6 != 2 or packet[1] & 127 != call.negotiated_payload_type:
            continue
        offset = 12 + (packet[0] & 15) * 4
        if packet[0] & 16:
            offset += 4 + 4 * int.from_bytes(packet[offset+2:offset+4], "big")
        end = len(packet) - (packet[-1] if packet[0] & 32 else 0)
        if offset >= end:
            continue
        if peer != (call.remote_media_ip, call.remote_media_port):
            if not call.rtp_latching_enabled or peer[0] not in (call.remote_media_ip, call.remote_sip_ip):
                continue
            call.remote_media_ip, call.remote_media_port = peer
        yield packet[offset:end]


def await_media(call, delay, stop):
    if not call.answered or call.invite_status != 200:
        return False
    start = time.monotonic()
    established = False
    call.speaker_media = True
    while not stop.is_set() and not call.server.outbound_call_finished(call):
        sent = call.server.send_outbound_rtp_frame(call)
        if not sent and time.monotonic() - start > .25:
            return False
        for _ in receive(call):
            established = True
        elapsed = time.monotonic() - start
        if sent and established and elapsed >= delay:
            return True
        if elapsed >= 10:
            return False
        stop.wait(.02)
    return False


def encode_mix(samples):
    pcm = array("h", (max(-32768, min(32767, sample)) for sample in samples))
    return _pcm16_to_ulaw_bytes(pcm.tobytes())


def conference_frames(caller, frames, isolated):
    if len(frames) <= 1:
        return next(iter(frames.values()), SILENCE), dict.fromkeys(frames, caller)
    sources = {peer: array("h", _ulaw_to_pcm16_bytes(frame)) for peer, frame in frames.items()}
    total = list(map(sum, zip(*sources.values())))
    if isolated:
        return encode_mix(total), dict.fromkeys(frames, caller)
    inbound = array("h", _ulaw_to_pcm16_bytes(caller))
    combined = [a + b for a, b in zip(total, inbound)]
    outgoing = {peer: encode_mix(a - b for a, b in zip(combined, own)) for peer, own in sources.items()}
    return encode_mix(total), outgoing


class Audio:
    def __init__(self):
        self.decoder = None
        self.buffer = bytearray()

    def push(self, codec, payload):
        if codec == "PCMU":
            frame = payload
        else:
            frame, self.decoder = decode_sip_rtp_payload(codec, payload, self.decoder)
        self.buffer.extend(frame)
        del self.buffer[:-960]

    def pop(self):
        if len(self.buffer) < 160:
            return SILENCE
        frame = bytes(self.buffer[:160])
        del self.buffer[:160]
        return frame


def session_type(base, server, argument, speaker_caller=None):
    identity = None
    if speaker_caller:
        identity = {"number": speaker_caller["cid"], "name": speaker_caller["cnam"], "private": False}
    mode, _, targets = argument.partition(":")

    class Intercom(base):
        accepts_rtp_socket = True

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.signal = None
            self.incoming_video = None
            self.video_leg = None
            self.video_require_both = False
            self.direct_offer = None
            self.direct_target = None
            self.on_answer = None
            self.early = {}
            self.caller = Audio()
            self.caller_held = False
            self.music = None
            self.direct_peer = None
            self.switching = False
            self.sdp_versions = [1, 1]
            self.stopped = self.stop_event
            self.joined = deque()
            self.participants = {}
            self.payload_generator = self.conference()

        def change_hold(self, peer, held):
            with self.lock:
                if peer is None:
                    self.caller_held = held
                else:
                    peer.on_hold = held
                if not held or not self.direct_target or self.switching:
                    return
                self.switching = True
                previous = self.direct_peer.direct_offer
                self.direct_peer.direct_offer = None
            threading.Thread(target=self.anchor_held_leg, args=(peer, previous), daemon=True).start()

        def anchor_held_leg(self, peer, previous):
            ok = False
            try:
                if peer is None:
                    ok = server.reanchor_transparent_call(self.direct_peer, self.stop_event)
                else:
                    with server.lock:
                        inbound = server.calls.get(self.inbound_id)
                        if not inbound or inbound["session"] is not self:
                            return
                        inbound["anchor"] = (inbound["local_ip"], inbound["local_port"])
                    target = server.reanchor_transparent_inbound(inbound)
                    ok = bool(target)
                    if target:
                        ip, port, codec, payload = target
                        server.set_session_media_target(self, ip, port)
                        server.set_session_codec(self, codec, payload)
                        inbound.update(remote_media_ip=ip, remote_media_port=port, codec=codec, codec_payload_type=payload)
                if not ok:
                    print_developer_log("SIP peer declined the hold media change")
            finally:
                with self.lock:
                    if ok:
                        self.direct_offer = None
                        self.direct_target = None
                    else:
                        self.direct_peer.direct_offer = previous
                    self.switching = False

        def mix(self, frames):
            if not self.caller_held and (self.music is None or self.music.file_playback) and not any(getattr(call, "on_hold", False) for call in frames):
                return conference_frames(self.caller.pop(), frames, mode != "open")
            active = {call:frame for call,frame in frames.items() if not getattr(call, "on_hold", False)}
            caller = self.caller.pop()
            play = bool(active) if self.caller_held else bool(frames and not active)
            if play and mode in ("direct", "outbound"):
                if self.music is None:
                    self.music = moh.Player(server)
                frame = self.music.next_frame()
                return (None, dict.fromkeys(active, frame)) if self.caller_held else (frame, {})
            if self.music is not None and not self.music.file_playback:
                self.music.stop()
                self.music = None
            if self.caller_held:
                return None, {}
            return conference_frames(caller, active, mode != "open")

        def _handle_dtmf(self, pt, payload):
            if pt == self.codec_info["payload_type"]:
                self.caller.push(self.codec_name, payload)
            else:
                super()._handle_dtmf(pt, payload)

        def progress(self, call, response, media_ready):
            if media_ready and response.get("body"):
                call.speaker_media = True
                call.media_path_primed = True
                with self.lock:
                    self.early.setdefault(call, Audio())

        def dial(self, key, username, method="", mute=False):
            call = None
            try:
                def dial_peer(offer):
                    return server.place_outbound_call(
                        str(key), username, custom_headers=speaker_headers(method, mute),
                        answer_timeout=45, cancel_event=self.stop_event, on_progress=self.progress,
                        direct_offer=offer, caller_identity=identity,
                        incoming_video=self.incoming_video, video_require_both=self.video_require_both,
                    )

                call = dial_peer(self.direct_offer)
                if (getattr(call, "direct_offer", None) and not call.answered
                        and call.invite_status in {415, 488, 606} and not self.stop_event.is_set()):
                    with self.lock:
                        self.early.pop(call, None)
                    call = dial_peer(None)
                if call.answered and not server.outbound_call_finished(call):
                    if getattr(call, "direct_offer", None) and not server.direct_answer_matches(call):
                        if not server.reanchor_transparent_call(call, self.stop_event):
                            return
                    call.speaker_media = True
                    call.intercom_session = self
                    with self.lock:
                        self.early.pop(call, None)
                        if not self.stop_event.is_set():
                            self.joined.append(call)
                            call = None
            except Exception as exc:
                print_developer_log(f"Intercom speaker {key} unavailable: {exc}")
            finally:
                if call and call.answered:
                    call.hangup()

        def read_frame(self, call, audio):
            for payload in receive(call):
                audio.push(call.negotiated_codec, payload)
            return audio.pop()

        def video_legs(self):
            with self.lock:
                if self.direct_target or self.caller_held:
                    return []
                peers = [peer.video_leg for peer in (self.participants or self.early).copy()
                         if not getattr(peer, "on_hold", False) and not getattr(peer, "direct_offer", None)]
                return [self.video_leg, *peers]

        def conference(self):
            from sip.triggers.paging import get_ringback_frame
            if mode == "outbound":
                trunk, number = targets.split(":",1)
                workers = [threading.Thread(target=self.dial, args=(trunk,number), daemon=True)]
            else:
                with server.connect_db() as conn, conn.cursor() as cur:
                    cur.execute("SELECT id,username,IF(device_kind='speaker',answer_method,''),"
                                "IF(device_kind='speaker',mute_mic,0) FROM `sip-trunks` "
                                "WHERE speaker_delay IS NOT NULL AND FIND_IN_SET(id,%s)", (targets,))
                    workers = [threading.Thread(target=self.dial, args=row, daemon=True) for row in cur.fetchall()]
            for worker in workers:
                worker.start()
            ringing = 0
            connected = False
            while not self.stop_event.is_set():
                with self.lock:
                    while self.joined:
                        peer = self.joined.popleft()
                        if not server.outbound_call_finished(peer):
                            self.participants[peer] = Audio()
                    if not self.participants and (connected or not any(w.is_alive() for w in workers)):
                        return
                    early = list(self.early.items())
                if not self.participants:
                    self.caller.buffer.clear()
                    frame = None
                    for peer, audio in early:
                        if server.outbound_call_finished(peer):
                            continue
                        if getattr(peer, "direct_offer", None):
                            if self.signal and server.direct_answer_matches(peer):
                                self.signal("183 Session Progress", peer)
                            continue
                        try:
                            server.send_outbound_rtp_frame(peer, SILENCE)
                            frame = self.read_frame(peer, audio)
                            if self.signal:
                                self.signal("183 Session Progress")
                            break
                        except (OSError, ValueError):
                            continue
                    yield frame if frame is not None else (None if self.signal else get_ringback_frame(ringing))
                    ringing += 1
                    continue
                if not connected:
                    connected = True
                    peer = next(iter(self.participants))
                    if getattr(peer, "direct_offer", None):
                        ip, port, _ = peer.direct_offer
                        self.direct_offer = (ip, port, {peer.negotiated_codec: peer.negotiated_payload_type})
                        self.direct_peer = peer
                        self.direct_target = (peer.remote_media_ip, peer.remote_media_port)
                        self.signal("200 OK", peer)
                        while self.direct_target and not self.stop_event.is_set() and not server.outbound_call_finished(peer):
                            yield None
                        if self.stop_event.is_set() or server.outbound_call_finished(peer):
                            return
                    elif self.signal:
                        self.signal("200 OK")
                    if self.on_answer:
                        yield from self.on_answer()
                frames = {}
                for call, audio in list(self.participants.items()):
                    if server.outbound_call_finished(call):
                        del self.participants[call]
                        continue
                    try:
                        frames[call] = self.read_frame(call, audio)
                    except (OSError, ValueError):
                        call.hangup()
                        del self.participants[call]
                inbound, outgoing = self.mix(frames)
                for call, payload in outgoing.items():
                    server.send_outbound_rtp_frame(call, payload)
                yield inbound

        def stop(self):
            super().stop()
            if self.video_leg:
                self.video_leg.close()

        def run(self):
            if self.video_leg:
                video.start_relay(self.stop_event, self.video_legs)
            try:
                super().run()
            finally:
                if self.video_leg:
                    self.video_leg.close()
                with self.lock:
                    self.stop_event.set()
                    calls = [*self.joined, *self.participants]
                if self.music is not None:
                    self.music.stop()
                for call in calls:
                    call.intercom_session = None
                    call.hangup()

    return Intercom

