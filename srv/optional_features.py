import os


CALL_RECORDING = "call_recording_enabled"
WAKEUP_CALLS = "wakeup_calls_enabled"


def feature_override(environment):
    value = os.getenv(environment, "").strip().lower()
    if value in {"true", "yes"}:
        return True
    if value in {"false", "no"}:
        return False
    return None


def feature_enabled(settings, setting, environment, default="0"):
    override = feature_override(environment)
    if override is not None:
        return override
    return str(settings.get(setting, default)).strip().lower() in {"1", "true", "yes", "on"}


def read_feature_enabled(connect, setting, environment, default="0"):
    override = feature_override(environment)
    if override is not None:
        return override
    conn = connect()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT value FROM systemsettings WHERE parameter=%s LIMIT 1", (setting,))
            row = cursor.fetchone()
    finally:
        conn.close()
    return feature_enabled({setting: row[0]} if row else {}, setting, environment, default)
