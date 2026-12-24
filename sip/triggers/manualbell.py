import os
import time
from pathlib import Path

from sip.triggers.paging import SipLivePageSession


trigger_name = "manualbell"


def handle(arg, sender=""):
    schedule, loop, sound = arg.split(":", 2)

    class ManualBell(SipLivePageSession):
        def __init__(self, remote_ip, remote_port, generator=None, on_finish=None):
            super().__init__(remote_ip, remote_port, "", generator, on_finish, sender)
            self.broadcast_type = "Bell"
            self.skip_page_tones = True

        def resolve_page_targets(self):
            from endpoints import get_db_connection
            from group_features import filtered_bell_group_ids, fetch_group_rows, regular_group_targets, monitor_targets_for_rows
            from srv.bell_feature import read_bells_enabled

            if not read_bells_enabled(get_db_connection):
                raise RuntimeError("Bells disabled")
            with get_db_connection() as db, db.cursor() as cur:
                cur.execute("SELECT default_sound FROM bell_schedules WHERE id=%s AND enabled=1", (schedule,))
                row = cur.fetchone()
                if not row:
                    raise RuntimeError("Bell schedule unavailable")
                file = sound or row[0]
                root = Path(os.getenv("ASSET_PATH", "/var/lib/openpagingserver/assets")).resolve()
                self.asset = (root / file).resolve()
                if self.asset.parent != root or not self.asset.is_file() or self.asset.suffix.lower() not in {".wav",".ogg",".mp3"}:
                    raise RuntimeError("Bell sound unavailable")
                cur.execute("SELECT group_id FROM bell_schedule_groups WHERE schedule_id=%s", (schedule,))
                value = ".".join(str(group[0]) for group in cur.fetchall())
                ids = filtered_bell_group_ids(cur, value) if value else []
                if not ids:
                    raise RuntimeError("No active bell groups")
                rows = fetch_group_rows(cur, ids)
            self.group_id = ".".join(ids)
            targets = regular_group_targets(rows) + monitor_targets_for_rows(rows, "bells")
            return self.group_id, list(dict.fromkeys(targets))

        def run(self):
            from endpoints import endpoint_pcm_audio_frames, endpoint_pcm_to_ulaw
            try:
                self.preflight()
                self.start_livepage_tracking()
                self.pre_tone_completed = True
                for beep in self.answer_beeps:
                    if self.end_requested.is_set():
                        return
                    self.send_rtp(beep)
                    self.stop_event.wait(.02)
                while not self.end_requested.is_set() and not self.stop_event.is_set():
                    deadline = None
                    for frame in endpoint_pcm_audio_frames("bell.wav", resolve_file=lambda _: str(self.asset)):
                        if self.end_requested.is_set() or self.stop_event.is_set():
                            return
                        deadline = (deadline or time.monotonic()) + .02
                        self.forward_pcm_payload(frame)
                        self.send_rtp(endpoint_pcm_to_ulaw(frame))
                        self.stop_event.wait(max(0, deadline - time.monotonic()))
                    if loop != "1" or deadline is None:
                        return
            finally:
                self.cleanup()

    return {"session_class": ManualBell}
