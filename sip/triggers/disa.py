import math
import re
import time

from sip.audio_utils import generate_wav, linear2ulaw
from sip.rtp import RTPSession
from sip.routes import accepts_prefix, matches


trigger_name = "disa"
SILENCE = b"\xff" * 160
IDLE_TIMEOUT = 30
AMBIGUOUS_TIMEOUT = 3


def normalize_extension(extension):
    return str(extension or "").strip().replace("%23", "#")


def tone_samples(frequencies, sample_count):
    samples = (
        sum(math.sin(math.tau * frequency * sample / 8000) for frequency in frequencies)
        for sample in range(sample_count)
    )
    return bytes(linear2ulaw(int(6000 * sample)) for sample in samples)


DIAL_TONE = tone_samples((400, 800), 160)
REORDER_CYCLE = tone_samples((600, 900), 2000) + b"\xff" * 2000
REORDER_FRAMES = tuple(REORDER_CYCLE[i:i + 160] for i in range(0, len(REORDER_CYCLE), 160))


def play_reorder():
    for _ in range(30):
        yield from REORDER_FRAMES


class DisaRTPSession(RTPSession):
    dtmf_debounce_seconds = 0

    def __init__(self, remote_ip, remote_port, on_finish=None, *,
                 load_extensions, route_extension):
        super().__init__(remote_ip, remote_port, on_finish=on_finish)
        self.load_extensions = load_extensions
        self.route_extension = route_extension
        self.payload_generator = self.collect_digits()

    def _handle_dtmf(self, pt, payload):
        if pt != self.codec_info["payload_type"] and len(payload) >= 4:
            super()._handle_dtmf(pt, payload)

    def collect_digits(self):
        deadline = time.monotonic() + IDLE_TIMEOUT
        yield SILENCE if self.get_digits() else DIAL_TONE
        candidates = {
            extension for extension in map(normalize_extension, self.load_extensions())
            if re.fullmatch(r"[0-9*#X]*\.?", extension) and extension
        }
        dialed = ""
        exact = False
        while not self.stop_event.is_set():
            now = time.monotonic()
            if now >= deadline:
                if exact:
                    break
                yield from play_reorder()
                return
            digits = self.get_digits()
            if len(digits) > len(dialed):
                dialed += digits[len(dialed)]
                candidates = {extension for extension in candidates if accepts_prefix(extension, dialed)}
                exact = any(matches(rule, dialed) for rule in candidates)
                if not candidates:
                    break
                if exact and not any(rule.endswith(".") or len(rule) > len(dialed) for rule in candidates):
                    break
                deadline = now + (AMBIGUOUS_TIMEOUT if exact else IDLE_TIMEOUT)
            yield SILENCE if dialed else DIAL_TONE

        if self.stop_event.is_set():
            return
        if not exact or not self.route_extension(self, dialed):
            yield from generate_wav("audio/404.wav")
            yield from play_reorder()


def handle(arg, *, load_extensions, route_extension):
    class BoundDisaRTPSession(DisaRTPSession):
        def __init__(self, remote_ip, remote_port, generator=None, on_finish=None):
            super().__init__(
                remote_ip, remote_port, on_finish,
                load_extensions=load_extensions, route_extension=route_extension,
            )

    return {"session_class": BoundDisaRTPSession}
