import shutil
import socket
import subprocess
import threading
from contextlib import closing

from endpoints import sip_play_asset_path
from sip import video
from sip.audio_utils import generate_wav
from sip.moh import decode
from sip.rtp import RTPSession


trigger_name = "playasset"

ENCODERS = {
    "H264": ("libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-profile:v", "baseline"),
    "VP8": ("libvpx", "-deadline", "realtime"),
    "H263": ("h263", "-s", "352x288", "-mb_info", "1100", "-rtpflags", "rfc2190"),
    "H263-1998": ("h263p", "-s", "352x288"),
    "MP4V-ES": ("mpeg4",),
    "H265": ("libx265", "-preset", "ultrafast", "-tune", "zerolatency", "-x265-params", "log-level=error:repeat-headers=1"),
}


def play_video(path, ffmpeg, leg, item, stop, paused):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as local:
        local.bind(("127.0.0.1", 0))
        local.settimeout(.05)
        port = local.getsockname()[1]
        encoder, *options = ENCODERS[item.codec]
        if item.codec == "H264":
            options += ["-x264-params", "repeat-headers=1:slice-max-size=1100"]
            if item.parameter("packetization-mode") == "0":
                options += ["-rtpflags", "h264_mode0"]
        try:
            process = subprocess.Popen(
                [ffmpeg, "-v", "error", "-nostdin", "-re", "-protocol_whitelist", "file", "-f", video.FILE_FORMATS[path.suffix.lower()], "-i", str(path),
                 "-map", "0:v:0", "-an", "-vf", "scale=trunc(min(640\\,iw)/2)*2:-2", "-r", "25",
                 "-pix_fmt", "yuv420p", "-g", "25", "-c:v", encoder, *options,
                 "-payload_type", str(item.payload), "-f", "rtp",
                 f"rtp://127.0.0.1:{port}?rtcpport={port}&pkt_size=1200"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            return
        try:
            while not stop.is_set():
                try:
                    packet, _ = local.recvfrom(65535)
                except socket.timeout:
                    if process.poll() is not None:
                        break
                    continue
                remote = leg.remote
                if not remote or not remote.receives or item not in remote.formats or paused():
                    continue
                if 192 <= packet[1] <= 223:
                    leg.control.sendto(packet, (remote.ip, remote.rtcp))
                else:
                    leg.socket.sendto(packet, (remote.ip, remote.port))
        except OSError:
            pass
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()


def asset_audio(path, duration):
    count = 0
    with closing(decode(path, file_format=video.FILE_FORMATS[path.suffix.lower()])) as frames:
        for frame in frames:
            count += 1
            yield frame
    for _ in range(count, round(duration * 50)):
        yield b"\xff" * 160


def handle(arg):
    path = sip_play_asset_path(arg)
    if path is None:
        return {
            "early_media_status": "404 Not Found",
            "generator": generate_wav("audio/404.wav"),
        }

    video_file = path.suffix.lower() in video.FILE_FORMATS
    frames = decode(path)
    if video_file:
        import av

        try:
            with av.open(str(path), options={"protocol_whitelist": "file"}, format=video.FILE_FORMATS[path.suffix.lower()]) as source:
                if not source.streams.video:
                    raise ValueError("Missing video stream")
                stream = source.streams.video[0]
                duration = (source.duration or 0) / av.time_base
                if not duration and stream.duration and stream.time_base:
                    duration = float(stream.duration * stream.time_base)
        except (ValueError, av.FFmpegError):
            return {
                "early_media_status": "404 Not Found",
                "generator": generate_wav("audio/404.wav"),
            }
        frames = asset_audio(path, duration)
    ffmpeg = shutil.which("ffmpeg") if video_file else None

    class PlayAssetSession(RTPSession):
        accepts_rtp_socket = True
        video_asset = video_file
        video_leg = None
        video_format = None

        def asset_video_answer(self, incoming, require_both):
            formats = [
                item for item in incoming.formats
                if item.codec != "H264" or item.parameter("packetization-mode") in {"0", "1"}
                and item.parameter("profile-level-id", "42e01f")[:2].lower() == "42"
            ]
            formats = [
                video.Format(item.codec, item.payload, f'packetization-mode={item.parameter("packetization-mode")}'
                             if item.codec == "H264" else "")
                for item in formats
            ]
            if self.thread is not None:
                formats = [item for item in formats if item == self.video_format]
            leg = self.video_leg
            answer = incoming.answer(leg.ip, leg.port, formats[:1], True, False) if ffmpeg and (
                not require_both or incoming.sends
            ) else None
            if answer:
                self.video_format = answer.formats[0]
            leg.set_remote(video.restrict(incoming, answer))
            return answer

        def stop(self):
            super().stop()
            if self.video_leg:
                self.video_leg.close()

        def run(self):
            if self.video_leg and self.video_leg.remote:
                threading.Thread(
                    target=play_video,
                    args=(path, ffmpeg, self.video_leg, self.video_format, self.stop_event,
                          lambda: getattr(self, "rtp_paused", False)),
                    daemon=True,
                ).start()
            try:
                with closing(frames):
                    super().run()
            finally:
                self.stop()

    return {"session_class": PlayAssetSession, "generator": frames}
