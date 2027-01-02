import json
import logging
import os
import queue
import threading
from pathlib import Path

from sip.codec import _pcm16_to_ulaw_bytes

SETTING = "sip_music_on_hold"
KINDS = {"phone", "consoleata", "ata"}
MODES = {"none": "No music on hold", "files": "Audio files", "linein": "Line-in", "network": "Network stream"}
SILENCE = b"\xff" * 160


def parse(raw):
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) and value.get("mode") in MODES else {}


def assets():
    root = Path(os.getenv("ASSET_PATH", "/var/lib/openpagingserver/assets"))
    try:
        return {path.name: path for path in sorted(root.iterdir(), key=lambda p: p.name.casefold())
                if path.suffix.lower() in (".wav", ".mp3") and not path.name.startswith(".")
                and not path.is_symlink() and path.is_file()}
    except OSError:
        return {}


def resolve(names, available):
    lookup = {name.casefold(): name for name in available}
    result = []
    for name in names:
        if not isinstance(name, str):
            continue
        key = name.casefold()
        result.append(lookup.get(key) or lookup.get(key+".mp3") or lookup.get(key+".wav") or name)
    return result


def from_form(form, current):
    import endpoints
    mode = form.get("moh_mode", "none")
    if mode not in MODES:
        raise ValueError("Choose a music on hold source.")
    files = form.getlist("moh_file")
    available = assets()
    previous = resolve(parse(current).get("files", []), available)
    if any(name not in available and name not in previous for name in files):
        raise ValueError("Select audio files from Assets.")
    if mode == "files" and not files:
        raise ValueError("Add at least one audio file for music on hold.")
    linein = form.get("moh_linein", "").strip()
    network = form.get("moh_network", "").strip()
    if mode in ("linein", "network"):
        endpoints.sip_play_stream_trigger(mode, linein if mode == "linein" else network)
    config = dict(mode=mode, files=files, linein=linein, network=network)
    if mode == "none" and form.get("moh_source") in ("files", "linein", "network"):
        config["source"] = form["moh_source"]
    encoded = json.dumps(config)
    if len(encoded) > 65000:
        raise ValueError("The music on hold playlist is too long.")
    return encoded


def decode(path, file_format=None):
    import av
    file_format = file_format or path.suffix[1:].lower()
    with av.open(str(path), options={"protocol_whitelist": "file"}, format=file_format) as source:
        if not source.streams.audio:
            return
        resampler = av.AudioResampler(format="s16", layout="mono", rate=8000)
        pending = bytearray()
        for frame in source.decode(audio=0):
            for block in resampler.resample(frame):
                pending.extend(bytes(block.planes[0])[:block.samples*2])
            while len(pending) >= 320:
                yield _pcm16_to_ulaw_bytes(bytes(pending[:320]))
                del pending[:320]
        for block in resampler.resample(None):
            pending.extend(bytes(block.planes[0])[:block.samples*2])
        for offset in range(0, len(pending), 320):
            yield _pcm16_to_ulaw_bytes(bytes(pending[offset:offset+320]).ljust(320, b"\0"))


class Player:
    def __init__(self, server):
        self.frames = queue.Queue(maxsize=25)
        self.stopped = threading.Event()
        self.source = None
        self.file_playback = False
        threading.Thread(target=self.run, args=(server,), name="sip-hold", daemon=True).start()

    def run(self, server):
        import endpoints
        try:
            config = parse(server.read_setting(SETTING))
            mode = config.get("mode")
            if mode in ("linein", "network"):
                item = config["network"] if mode == "network" else {"kind":"linein", "input_id":config["linein"]}
                chain = endpoints.StandbySourceChain(endpoints.multicast_rtp_clean_source_list([item]))
                try:
                    chain.start()
                    self.source = chain
                    self.stopped.wait()
                finally:
                    self.source = None
                    chain.stop()
            elif mode == "files":
                self.file_playback = True
                while not self.stopped.is_set():
                    available = assets()
                    played = False
                    for name in resolve(config.get("files", []), available):
                        if name not in available:
                            continue
                        try:
                            for frame in decode(available[name]):
                                played = True
                                self.frames.put(frame)
                                if self.stopped.is_set():
                                    return
                        except (OSError, ValueError, EOFError, IndexError):
                            logging.warning("Cannot decode hold music asset %s", name)
                    if not played:
                        self.stopped.wait(5)
        except Exception:
            logging.exception("Music on hold unavailable")

    def next_frame(self):
        source = self.source
        if source is not None:
            from endpoints import endpoint_pcm_to_ulaw
            return endpoint_pcm_to_ulaw(source.next_frame())
        try:
            return self.frames.get_nowait()
        except queue.Empty:
            return SILENCE

    def stop(self):
        self.stopped.set()
        if self.file_playback:
            try:
                self.frames.get_nowait()
            except queue.Empty:
                pass
