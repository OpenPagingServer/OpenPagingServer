"""Per-user notification settings shared by web, desktop and email delivery."""

import json

COLUMN = "notification_preferences"
SETTINGS_PATH = "/user/settings?tab=notifications"
ROWS = ("account", "low", "normal", "high", "emergency")
CHANNELS = ("desktop", "mobile", "email")


def forced(row, channel):
    return row == "emergency" or (row == "account" and channel == "email")


def preferences(raw=None):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    raw = raw if isinstance(raw, dict) else {}
    result = {}
    for row in ROWS:
        saved = raw.get(row)
        saved = saved if isinstance(saved, dict) else {}
        result[row] = {channel: forced(row, channel) or saved.get(channel) is not False for channel in CHANNELS}
    return result


def broadcast_allowed(raw, priority, channel):
    row = str(priority or "").strip().lower()
    row = row if row in ROWS[1:] else "normal"
    return preferences(raw)[row][channel]
