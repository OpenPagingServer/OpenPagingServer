import logging
import os
import threading
from pathlib import Path

import pymysql
from dotenv import load_dotenv

from broadcasts import create_custom_broadcast, expire_message_rule_broadcasts
from srv.system_messages import load_panic_message


load_dotenv(Path(__file__).resolve().parents[2] / ".env")

trigger_name = "panic"

DB_HOST = os.getenv("DB_HOST")
DB_USER = os.getenv("DB_USER")
DB_PASS = os.getenv("DB_PASS")
DB_NAME = os.getenv("DB_NAME")


def db():
    return pymysql.connect(
        host=DB_HOST,
        user=DB_USER,
        password=DB_PASS,
        database=DB_NAME,
    )


def clean_groups(value):
    groups = []
    for part in str(value or "").replace(",", ".").split("."):
        group_id = part.strip()
        if group_id and group_id not in groups:
            groups.append(group_id)
    return ".".join(groups)


def normalized_identity(sender="", sender_context=None):
    context = dict(sender_context or {})
    cid = str(context.get("cid") or sender or "").strip()
    cnam = str(context.get("cnam") or cid or "Unknown").strip()
    cid = cid or cnam or "Unknown"
    return cnam, cid


def send_alert(groups, sender="", sender_context=None):
    group_value = clean_groups(groups)
    if not group_value:
        return

    cnam, cid = normalized_identity(sender, sender_context)
    conn = db()
    try:
        with conn.cursor() as cur:
            values = load_panic_message(cur)
            values.update(cnam=cnam, cid=cid)
            broadcast_id, expires_rule = create_custom_broadcast(
                cur,
                values,
                groups=group_value,
                sender=(sender_context or {}).get("sender") or f"{cnam} ({cid})",
            )
            expire_message_rule_broadcasts(cur, expires_rule, [broadcast_id],
                                          trigger_groups=group_value, trigger_priority=values["priority"])
        conn.commit()
        return broadcast_id
    finally:
        conn.close()


def dispatch_silently(groups, sender, sender_context):
    finished = threading.Event()

    def dispatch():
        try:
            send_alert(groups, sender, sender_context)
        except Exception:
            logging.exception("Could not send SIP panic alert")
        finally:
            finished.set()

    threading.Thread(target=dispatch, daemon=True, name="sip-panic-alert").start()
    while not finished.is_set():
        yield b"\xff" * 160


def handle(arg, group="", sender="", sender_context=None):
    return {"generator": dispatch_silently(group or arg, sender, sender_context)}
