import random
import select
import struct
import threading
import time
from itertools import repeat

import livepaged
from sip.audio_utils import generate_wav
from sip.codec import decode_sip_rtp_payload_to_pcm_s16le_48k_stereo
from sip.triggers.paging import BEEP_FRAME, SILENCE_FRAME

try:
    from sip.rtp import RTPSession
except ImportError:
    from sip.rtp import RTPSession


class SipValetPageSession(RTPSession):
    accepts_rtp_socket = True

    def __init__(self, *args, group, sender, **kwargs):
        super().__init__(*args, **kwargs)
        self.group = group
        self.sender = sender
        self.phase = "intro"
        self.sequence = random.getrandbits(16)
        self.timestamp = random.getrandbits(32)
        self.ssrc = random.getrandbits(32)
        self.decoder = None

    def _append_digit(self, digit):
        with self.lock:
            if self.phase == "prompt":
                next_phase = "beep"
            elif self.phase == "record" and digit == "#":
                next_phase = "menu"
            elif self.phase in {"menu", "review", "restart_review"}:
                next_phase = {"1": "sending", "2": "restart_review", "3": "intro", "4": "cancel"}.get(digit, self.phase)
                if digit == "#" and self.phase in {"review", "restart_review"}:
                    next_phase = "menu"
            else:
                return
            if next_phase != self.phase:
                self.phase = next_phase

    def on_remote_hangup(self):
        with self.lock:
            if self.phase in {"record", "menu", "review", "restart_review", "sending"}:
                self.phase = "send"
            elif self.phase != "send":
                self.phase = "cancel"

    def step(self, frames, phase, recording):
        deadline = time.monotonic()
        for frame in frames:
            if self.stop_event.is_set() or self.phase != phase:
                return
            if not self.rtp_paused:
                encoded = self.encode_payload(frame)
                if encoded:
                    packet = self.build_packet(self.sequence, self.timestamp, self.ssrc, encoded)
                    self.socket.sendto(packet, (self.target_ip, self.target_port))
                    self.sequence = (self.sequence + 1) & 0xFFFF
                    self.timestamp = (self.timestamp + self.codec_info["samples_per_frame"]) & 0xFFFFFFFF
            deadline = max(deadline + 0.02, time.monotonic())
            while not self.stop_event.is_set() and self.phase == phase:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([self.socket], [], [], remaining)[0]:
                    break
                packet, addr = self.socket.recvfrom(4096)
                self._learn_packet_source(addr, packet)
                if addr[:2] != (self.target_ip, self.target_port) or self.rtp_paused:
                    continue
                self.receive(packet, recording)

    def receive(self, packet, recording):
        payload_type = self.codec_info["payload_type"]
        payload = livepaged.parse_rtp_payload(packet, payload_type)
        if payload:
            if self.phase != "record":
                return
            pcm, self.decoder = decode_sip_rtp_payload_to_pcm_s16le_48k_stereo(
                self.codec_name, payload, decoder_state=self.decoder,
            )
            with self.lock:
                if self.phase == "record" and recording.append(pcm):
                    self.phase = "menu"
        elif event := livepaged.parse_rtp_payload(packet, 101):
            if len(event) == 4:
                self._last_rtp_timestamp = struct.unpack_from("!I", packet, 4)[0]
                self._handle_dtmf(101, event)

    def advance(self, phase, next_phase):
        with self.lock:
            if self.phase == phase:
                self.phase = next_phase

    def deliver(self, recording, audio_started):
        try:
            livepaged.play_valet_recording(
                recording, self.group, self.sender, on_audio_started=audio_started.set,
            )
        except Exception:
            livepaged.logger.exception("Unable to send Valet page")
        finally:
            audio_started.set()
            recording.close()

    def run(self):
        recording = None
        try:
            recording = livepaged.ValetRecording()
            self.step(self.payload_generator or (), "intro", recording)
            while not self.stop_event.is_set():
                phase = self.phase
                if phase == "intro":
                    recording.reset()
                    if self.decoder is not None:
                        self.decoder.close()
                    self.decoder = None
                    self.advance(phase, "prompt")
                elif phase == "prompt":
                    self.step(generate_wav("audio/valet-start.wav"), phase, recording)
                    self.advance(phase, "beep")
                elif phase == "beep":
                    self.step(repeat(BEEP_FRAME, 25), phase, recording)
                    if not self.stop_event.is_set():
                        self.advance(phase, "record")
                elif phase == "record":
                    self.step(repeat(SILENCE_FRAME, recording.seconds * 50), phase, recording)
                    self.advance(phase, "menu")
                elif phase == "menu":
                    self.step(generate_wav("audio/valet-menu.wav"), phase, recording)
                    self.step(repeat(SILENCE_FRAME), phase, recording)
                elif phase == "restart_review":
                    self.advance(phase, "review")
                elif phase == "review":
                    self.step(map(livepaged.endpoint_pcm_to_ulaw, recording.frames()), phase, recording)
                    self.advance(phase, "menu")
                elif phase == "sending":
                    if recording.size:
                        audio_started = threading.Event()
                        threading.Thread(target=self.deliver, args=(recording, audio_started), daemon=True).start()
                        recording = None
                        self.step(iter(lambda: None if audio_started.is_set() else SILENCE_FRAME, None), phase, None)
                    self.step(generate_wav("audio/sending.wav"), phase, recording)
                    self.advance(phase, "send")
                else:
                    break
        except Exception:
            if not self.stop_event.is_set():
                livepaged.logger.exception("Unable to record Valet page")
        finally:
            self.stop()
            try:
                if self.decoder is not None:
                    self.decoder.close()
                if self.codec_encoder is not None:
                    self.codec_encoder.close()
                if self.on_finish is not None:
                    self.on_finish()
                if recording is not None and self.phase == "send" and recording.size:
                    livepaged.play_valet_recording(recording, self.group, self.sender)
            except Exception:
                livepaged.logger.exception("Unable to finish Valet page")
            finally:
                if recording is not None:
                    recording.close()
