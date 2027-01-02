from srv import print_developer_log

import math
import os
import struct
import time
import random
import re
import select
import wave

from sip.rtp import RTPSession

ULAW_TO_LINEAR = []
for i in range(256):
    u_val = ~i & 0xFF
    sign = u_val & 0x80
    exponent = (u_val >> 4) & 0x07
    mantissa = u_val & 0x0F
    sample = (mantissa << 3) + 0x84
    sample <<= exponent
    sample -= 0x84
    ULAW_TO_LINEAR.append(-sample if sign else sample)
def linear2ulaw(sample):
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
    return ~(sign | (exponent << 4) | mantissa) & 0xFF

def generate_tone(frequency, duration):
    phase = 0.0
    step = 2.0 * math.pi * frequency / 8000.0
    num_frames = int(duration * 50)
    for _ in range(num_frames):
        payload = bytearray()
        for _ in range(160):
            pcm = int(12000 * math.sin(phase))
            payload.append(linear2ulaw(pcm))
            phase += step
        yield bytes(payload)


def generate_supervision_beeps(frequency, *, disconnect=False):
    samples = 640 if disconnect else 224
    burst = bytes(
        linear2ulaw(int(6000 * math.sin(math.tau * frequency * i / 8000)))
        for i in range(samples)
    )
    audio = burst + b"\xff" * 1000 + burst if disconnect else burst
    for offset in range(0, len(audio), 160):
        yield audio[offset:offset + 160].ljust(160, b"\xff")


def generate_wav(filepath):
    script_dir = os.path.dirname(os.path.abspath(__file__))
    full_path = os.path.normpath(os.path.join(script_dir, filepath) if not os.path.isabs(filepath) else filepath)
    if not os.path.exists(full_path):
        print_developer_log(f"[Warning] Audio file not found: {full_path}")
        return

    try:
        with wave.open(full_path, 'rb') as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()

            chunk_size = int(framerate * 0.02)

            while True:
                raw_frames = wf.readframes(chunk_size)
                if not raw_frames:
                    break

                actual_frames = len(raw_frames) // (sampwidth * channels)
                payload = bytearray()

                for i in range(160):
                    if actual_frames > 0:
                        orig_idx = int(i * actual_frames / 160)
                        if orig_idx >= actual_frames:
                            orig_idx = actual_frames - 1

                        byte_idx = orig_idx * sampwidth * channels

                        if sampwidth == 2:
                            sample = struct.unpack('<h', raw_frames[byte_idx:byte_idx+2])[0]
                        elif sampwidth == 1:
                            sample = (raw_frames[byte_idx] - 128) * 256
                        else:
                            sample = 0
                    else:
                        sample = 0

                    payload.append(linear2ulaw(sample))

                yield bytes(payload)
    except Exception as e:
        print_developer_log(f"[Warning] Error reading WAV {full_path}: {e}")

def chain_generators(*generators):
    for gen in generators:
        if gen:
            yield from gen

class EchoRTPSession(RTPSession):
    accepts_rtp_socket = True
    telephone_event_payload = 101
    signaling_ip = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.answer_beeps = ()
        self.video_leg = None
        self.sequence = random.randrange(65536)
        self.timestamp = random.getrandbits(32)
        self.ssrc = random.getrandbits(32)
        self.video_ssrc = struct.pack("!I", random.getrandbits(32))
        self.echo_source = None
        self.echo_offset = 0

    def set_audio_offer(self, body):
        media = re.search(r"(?im)^m=audio [^\r\n]+[\s\S]*?(?=^m=|\Z)", body)
        self.telephone_event_payload = None
        if media:
            payloads = media[0].splitlines()[0].split()[3:]
            for match in re.finditer(r"(?im)^a=rtpmap:([0-9]{1,3})[ \t]+telephone-event/8000\b", media[0]):
                pt = int(match[1])
                if 96 <= pt <= 127 and match[1] in payloads and pt != self.codec_info["payload_type"]:
                    self.telephone_event_payload = pt
                    break

    def stop(self):
        super().stop()
        if self.video_leg:
            self.video_leg.close()

    def send_audio(self, payload, marker=0):
        packet = self.build_packet(self.sequence, self.timestamp, self.ssrc, payload)
        if marker:
            packet = packet[:1] + bytes([packet[1] | marker]) + packet[2:]
        self.socket.sendto(packet, (self.target_ip, self.target_port))
        self.sequence = (self.sequence + 1) & 0xFFFF
        self.timestamp = (self.timestamp + self.codec_info["samples_per_frame"]) & 0xFFFFFFFF

    def receive_audio(self, echo):
        packet, sender = self.socket.recvfrom(65535)
        if len(packet) < 12 or packet[0] >> 6 != 2 or sender[0] not in (self.target_ip, self.signaling_ip):
            return
        if packet[0] & 32:
            padding = packet[-1]
            if not padding or len(packet) - padding < 12:
                return
            packet = packet[:-padding]
        pt, payload = self._parse_rtp(packet)
        if not payload:
            return
        if pt == self.codec_info["payload_type"]:
            self._learn_packet_source(sender, packet)
            if echo and not self.rtp_paused:
                source = (packet[8:12], self.codec_name)
                timestamp = self._last_rtp_timestamp
                if self.echo_source != source:
                    self.echo_source = source
                    self.echo_offset = self.timestamp - timestamp
                self.timestamp = (timestamp + self.echo_offset) & 0xFFFFFFFF
                self.send_audio(payload, packet[1] & 128)
        elif pt == self.telephone_event_payload and len(payload) >= 4:
            self._handle_dtmf(pt, payload)

    def receive_video(self, leg):
        packet, sender = leg.socket.recvfrom(65535)
        remote = leg.remote
        if (remote and not self.rtp_paused and sender[0] == remote.ip and len(packet) > 12
                and packet[0] >> 6 == 2 and packet[1] & 127 == remote.formats[0].payload):
            leg.socket.sendto(packet[:8] + self.video_ssrc + packet[12:], sender)

    def receive_until(self, deadline, echo):
        while not self.stop_event.is_set() and "#" not in self.get_digits():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            leg = self.video_leg
            sockets = [self.socket]
            if leg and leg.remote:
                sockets.append(leg.socket)
            ready, _, _ = select.select(sockets, [], [], remaining)
            if self.socket in ready:
                self.receive_audio(echo)
            if leg and leg.socket in ready:
                self.receive_video(leg)
        return False

    def play_prompt(self, frames):
        deadline = time.monotonic()
        for frame in frames:
            if self.stop_event.is_set():
                return False
            if not self.rtp_paused:
                payload = self.encode_payload(frame)
                if payload:
                    self.send_audio(payload)
            deadline += .02
            if not self.receive_until(deadline, False):
                return False
        return True

    def run(self):
        try:
            intro = chain_generators(self.payload_generator, generate_wav("audio/echotest.wav"))
            if self.play_prompt(intro):
                while self.receive_until(time.monotonic() + .1, True):
                    pass
            if not self.stop_event.is_set():
                self.clear_digits()
                self.play_prompt(generate_wav("audio/echotestdone.wav"))
        except (OSError, ValueError):
            pass
        finally:
            self.stop()
            if self.codec_encoder:
                self.codec_encoder.close()
            if self.on_finish:
                self.on_finish()
