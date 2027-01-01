

import os
import sys
import time
import uuid
from pathlib import Path

import pymysql
from dotenv import load_dotenv

from broadcasts import (
    create_broadcast_from_template,
    expire_message_rule_broadcasts,
    expire_broadcasts_triggered_by_template,
    fetch_template,
)
from endpoints import connect_endpoint_ipc
from group_features import apply_all_recipients_policy
from srv import print_developer_log, write_daemon_debug_log

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

DB_HOST = os.getenv("DB_HOST")
DB_USER = os.getenv("DB_USER")
DB_PASS = os.getenv("DB_PASS")
DB_NAME = os.getenv("DB_NAME")
DEBUG = os.getenv("DEBUG", "").strip().lower() == "true"

def get_db_connection():
    return pymysql.connect(
        host=DB_HOST,
        user=DB_USER,
        password=DB_PASS,
        database=DB_NAME,
    )

def debug_log(message):
    if DEBUG:
        write_daemon_debug_log("sendmsgd_debug.log", time.strftime("%Y-%m-%d %H:%M:%S"), message)

def connect_ipc():
    return connect_endpoint_ipc(timeout=10)

def send_broadcast_ipc(stream_id, broadcast_id):
    sock = None
    try:
        sock = connect_ipc()
        command = f"BROADCAST {stream_id} {broadcast_id}\n"
        sock.sendall(command.encode("utf-8"))
        response = sock.recv(1024)
        debug_log(f"BROADCAST stream={stream_id} broadcast={broadcast_id} response={response!r}")
        return b"DONE" in response
    except Exception as exc:
        debug_log(f"BROADCAST stream={stream_id} broadcast={broadcast_id} error={exc}")
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

def main():
    if len(sys.argv) < 3:
        print_developer_log("sendmsgd.py requires group_id and message_id", file=sys.stderr)
        sys.exit(1)

    group_id = sys.argv[1]
    message_id = sys.argv[2]
    stream_id = uuid.uuid4().hex

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            group_id, removed_all = apply_all_recipients_policy(group_id, cursor=cur)
            if removed_all and not group_id:
                debug_log("dropped message before insert: sending to all recipients is disabled")
                return
            template = fetch_template(cur, message_id)
            if not template:
                print_developer_log(f"Message '{message_id}' was not found", file=sys.stderr)
                sys.exit(1)
            broadcast_id, expires_rule = create_broadcast_from_template(cur, template, group_id, sender="sendmsgd")
            trigger_priority = template.get("priority")
            if str(trigger_priority or "").strip().lower() != "emergency":
                expire_message_rule_broadcasts(
                    cur,
                    expires_rule,
                    exclude_broadcast_ids=[broadcast_id],
                    trigger_groups=group_id,
                )
                expire_broadcasts_triggered_by_template(
                    cur,
                    message_id,
                    exclude_broadcast_ids=[broadcast_id],
                    trigger_groups=group_id,
                )
        conn.commit()
    finally:
        conn.close()

    debug_log(f"created broadcast={broadcast_id} template={message_id} group={group_id} expires_rule={expires_rule!r}")

    if not send_broadcast_ipc(stream_id, broadcast_id):
        debug_log(f"broadcast={broadcast_id} will be picked up by the endpoint delivery watcher")


if __name__ == "__main__":
    main()
