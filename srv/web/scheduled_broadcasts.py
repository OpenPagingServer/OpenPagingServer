import json
import logging
import threading
import time
from datetime import datetime
from functools import lru_cache
from uuid import uuid4

from werkzeug.exceptions import Forbidden

from active_broadcast_store import fetch_active_broadcast
from srv.web import app as web


@lru_cache(maxsize=1)
def ensure_schema():
    web.execute("""
        CREATE TABLE IF NOT EXISTS scheduled_broadcasts (
            id CHAR(32) PRIMARY KEY,
            sender_user_id BIGINT NOT NULL,
            send_at DATETIME NOT NULL,
            payload MEDIUMTEXT NOT NULL,
            failed TINYINT(1) NOT NULL DEFAULT 0,
            INDEX scheduled_due (failed, send_at),
            INDEX scheduled_sender (sender_user_id, send_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)


def enqueue(user, review, times):
    ensure_schema()
    record = review["record"]

    def rows():
        for index, when in enumerate(times):
            broadcast_id = uuid4().hex if index else record["id"]
            payload = json.dumps(dict(record, id=broadcast_id), ensure_ascii=False)
            yield broadcast_id, user["id"], when, payload

    with web.db() as conn, conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO scheduled_broadcasts (id, sender_user_id, send_at, payload) VALUES (%s,%s,%s,%s)", rows(),
        )
        conn.commit()


def enqueue_plugin(cursor, package, record, when):
    payload = dict(record, expires=record["expires_rule"], _plugin=[package.key, package.digest])
    payload.pop("issued")
    cursor.execute(
        "INSERT INTO scheduled_broadcasts (id, sender_user_id, send_at, payload) VALUES (%s,0,%s,%s)",
        (record["id"], when, json.dumps(payload, ensure_ascii=False)),
    )


def visible(user, cursor, can_manage, can_send, matches):
    ensure_schema()
    sql = "SELECT sender_user_id, send_at, failed, payload FROM scheduled_broadcasts"
    cursor.execute(sql + ("" if can_manage else " WHERE sender_user_id=%s") + " ORDER BY send_at",
                   () if can_manage else (user["id"],))
    result = []
    if can_manage:
        groups = web.accessible_group_ids_for_user(user)
        templates = web.accessible_message_ids_for_user(user)
    for row in cursor.fetchall():
        record = json.loads(row["payload"])
        owned = can_send and str(row["sender_user_id"]) == str(user["id"])
        if owned or (can_manage and matches(record, cursor, groups, templates)):
            result.append(dict(record, scheduled_at=row["send_at"], schedule_failed=row["failed"]))
    return result


def change_schedule(user, identifier, can_manage, can_send, matches, when=None, original=None):
    ensure_schema()
    with web.db() as conn, conn.cursor() as cur:
        cur.execute("SELECT sender_user_id, payload, send_at, failed FROM scheduled_broadcasts WHERE id=%s FOR UPDATE", (identifier,))
        row = cur.fetchone()
        if not row:
            return False
        owned = can_send and str(row["sender_user_id"]) == str(user["id"])
        if not owned and not (
            can_manage and matches(json.loads(row["payload"]), cur, web.accessible_group_ids_for_user(user),
                                   web.accessible_message_ids_for_user(user))
        ):
            return False
        if when is None:
            cur.execute("DELETE FROM scheduled_broadcasts WHERE id=%s", (identifier,))
        else:
            if row["failed"] or row["send_at"].isoformat(timespec="minutes") != original or when <= datetime.now():
                return False
            cur.execute("UPDATE scheduled_broadcasts SET send_at=%s WHERE id=%s", (when, identifier))
        conn.commit()
        return True


def dispatch(row, cursor):
    if fetch_active_broadcast(row["id"]) or web.query_one("SELECT 1 FROM broadcasts WHERE id=%s LIMIT 1", (row["id"],)):
        return True
    record = json.loads(row["payload"])
    if "_plugin" in record:
        from srv.plugins import dispatch_scheduled_broadcast

        return dispatch_scheduled_broadcast(cursor, record)

    from srv.web.pages.messages.review import send_reviewed_message, validate_review

    user = web.fetch_identity_user_by_id(row["sender_user_id"])
    if not user or web.user_account_is_expired(user) or not web.email_sign_in_allowed(user) or not web.can_send_messages(user):
        return False
    if not record.get("template_id") and (web.demo_mode_active() or web.is_receiver_user(user)):
        return False
    review = {"record": record, "groups": record["groups"].split(".")}
    try:
        allowed = validate_review(user, review)
    except Forbidden:
        return False
    if not all(group in allowed for group in review["groups"]):
        return False
    send_reviewed_message(review, user)
    return True


def run_due():
    ensure_schema()
    due = web.query_all("SELECT id FROM scheduled_broadcasts WHERE failed=0 AND send_at<=%s ORDER BY send_at LIMIT 100",
                        (datetime.now(),))
    for item in due:
        with web.db() as conn, conn.cursor() as cur:
            cur.execute("SELECT id, sender_user_id, payload FROM scheduled_broadcasts "
                        "WHERE id=%s AND failed=0 AND send_at<=%s FOR UPDATE", (item["id"], datetime.now()))
            row = cur.fetchone()
            if not row:
                continue
            cur.execute("SAVEPOINT scheduled_dispatch")
            try:
                delivered = dispatch(row, cur)
            except web.pymysql.OperationalError:
                raise
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT scheduled_dispatch")
                logging.exception("Scheduled broadcast %s failed", row["id"])
                delivered = False
            if delivered:
                cur.execute("DELETE FROM scheduled_broadcasts WHERE id=%s", (row["id"],))
            else:
                cur.execute("UPDATE scheduled_broadcasts SET failed=1 WHERE id=%s", (row["id"],))
            conn.commit()


def worker():
    while True:
        try:
            with web.app.app_context():
                run_due()
            time.sleep(1)
        except Exception:
            logging.exception("Scheduled broadcast worker failed")
            time.sleep(10)


def start_worker():
    thread = threading.Thread(target=worker, name="scheduled-broadcasts", daemon=True)
    thread.start()
    return thread
