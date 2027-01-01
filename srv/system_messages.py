import json
import logging


PANIC_MESSAGE_SETTING = "system_message_panic"
PANIC_TEXT = "${sender:[CNAM]} (${sender:[CID]}) pressed a panic button at ${date+time}"
PANIC_DEFAULTS = {
    "name": "Panic Button",
    "type": "text+audio",
    "shortmessage": PANIC_TEXT,
    "longmessage": PANIC_TEXT,
    "audio": "OPS-FastPulse-400Tria.wav:silence/1000/seconds:OPS-PanicButton.wav",
    "expires": "manual",
    "priority": "Emergency",
    "image": "",
    "icon": "",
    "color": "",
    "font": "",
    "public_message": None,
    "vendor_specific": "",
    "response_form": None,
}


def load_panic_message(cursor):
    cursor.execute("SELECT value FROM systemsettings WHERE parameter=%s", (PANIC_MESSAGE_SETTING,))
    row = cursor.fetchone()
    defaults = PANIC_DEFAULTS.copy()
    if not row:
        return defaults
    try:
        saved = json.loads(row["value"] if isinstance(row, dict) else row[0])
        if isinstance(saved, dict):
            defaults.update({name: saved[name] for name in defaults.keys() & saved.keys()})
    except (TypeError, ValueError):
        logging.exception("Could not load the saved panic message")
    return defaults
