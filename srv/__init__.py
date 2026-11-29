import os


PRODUCTION_WARNING = (
    "WARNING! Developer mode is enabled on this system. "
    "Do not use this system for production use."
)
DASHBOARD_WARNING = (
    "WARNING! Developer mode is enabled on this system. "
    "Production use of this system is not recommended or supported. "
    "Please contact your system admin for info."
)


def developer_mode_enabled():
    return os.getenv("DEV_MODE", "").strip().lower() in {"1", "true", "yes", "on"}


def developer_log_message(message):
    if developer_mode_enabled() and message:
        message = str(message)
        if not message.startswith(PRODUCTION_WARNING + "\n"):
            return PRODUCTION_WARNING + "\n" + message
    return message


def developer_short_message(message):
    if developer_mode_enabled() and message:
        text = str(message).rstrip()
        if text and text != "DEVMODE" and not text.endswith(" DEVMODE"):
            return text + " DEVMODE"
    return message


def print_developer_log(message, **kwargs):
    print(developer_log_message(message), **kwargs)


def filter_developer_log(record):
    if developer_mode_enabled() and record.msg:
        record.msg = developer_log_message(record.msg)
    return True
