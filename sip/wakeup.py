"""Persistent wake-up call queue and outbound SIP playback."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import time

from sip.audio_utils import generate_wav
from sip import routes
from srv import print_developer_log
from srv.optional_features import WAKEUP_CALLS, read_feature_enabled


ENVIRONMENT = "FEATURE_WAKEUPCALL"
ORIGIN_TRUNK = "origin"
AUDIO_DIR = Path(__file__).resolve().parent / "audio" / "wakeup"
NUMBER = re.compile(r"\+?[0-9*#]{1,32}")
SCHEMA = """
    CREATE TABLE IF NOT EXISTS ops_wakeup_calls (
        id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
        scheduled_at DATETIME NOT NULL,
        trunk_id VARCHAR(64) NOT NULL,
        destination VARCHAR(33) NOT NULL,
        status ENUM('pending','calling','sent','failed') NOT NULL DEFAULT 'pending',
        UNIQUE KEY wakeup_slot (trunk_id, destination, scheduled_at),
        KEY wakeup_due (status, scheduled_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


def enabled(connect):
    return read_feature_enabled(connect, WAKEUP_CALLS, ENVIRONMENT)


def ensure_schema(connect):
    conn = connect()
    try:
        with conn.cursor() as cursor:
            cursor.execute(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def valid_destination(value):
    return bool(NUMBER.fullmatch(str(value or "")))


def to_utc(local):
    utc = local.astimezone(timezone.utc)
    if utc.astimezone().replace(tzinfo=None) != local:
        raise ValueError("This time does not exist in the server time zone.")
    return utc.replace(tzinfo=None)


def next_call_time(digits, now=None, *, period=None):
    if not re.fullmatch(r"[0-9]{4}", digits):
        raise ValueError("Enter a four-digit time.")
    hour, minute = int(digits[:2]), int(digits[2:])
    if period is not None:
        if period not in ("am", "pm") or not 1 <= hour <= 12:
            raise ValueError("Enter an hour from 01 to 12.")
        hour = hour % 12 + (12 if period == "pm" else 0)
    now = now or datetime.now()
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return to_utc(candidate)


def valid_route(connect, route):
    token = str(route or "")
    if not re.fullmatch(r"(?:partition:)?[0-9]+", token):
        return False
    table = "sip_partitions" if token.startswith("partition:") else "`sip-trunks`"
    with connect() as db, db.cursor() as cur:
        cur.execute(f"SELECT id FROM {table} WHERE id=%s", (token.split(":")[-1],))
        return bool(cur.fetchone())


def schedule(connect, trunk_id, destination, when):
    if not valid_destination(destination) or not valid_route(connect, trunk_id):
        raise ValueError("Choose a partition or direct trunk and enter a valid destination.")
    if when <= datetime.now(timezone.utc).replace(tzinfo=None):
        raise ValueError("Choose a time in the future.")
    conn = connect()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                INSERT INTO ops_wakeup_calls (scheduled_at, trunk_id, destination)
                VALUES (%s, %s, %s) ON DUPLICATE KEY UPDATE id=id
            """, (when, trunk_id, destination))
        conn.commit()
    finally:
        conn.close()


def delete_pending(connect, call_id, *, caller=None):
    query = "DELETE FROM ops_wakeup_calls WHERE id=%s AND status='pending'"
    params = (call_id,)
    if caller is not None:
        query += " AND trunk_id=%s AND destination=%s AND scheduled_at>UTC_TIMESTAMP()"
        params += caller
    with connect() as conn, conn.cursor() as cursor:
        cursor.execute(query, params)
        deleted = cursor.rowcount == 1
        conn.commit()
        return deleted


def caller_schedule(connect, trunk_id, destination):
    conn = connect()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT id, scheduled_at FROM ops_wakeup_calls
                WHERE status='pending' AND scheduled_at>UTC_TIMESTAMP()
                    AND trunk_id=%s AND destination=%s
                ORDER BY scheduled_at, id
            """, (trunk_id, destination))
            return cursor.fetchall()
    finally:
        conn.close()


def prompt(name):
    return generate_wav(str(AUDIO_DIR / f"{name}.wav"))


def speak_time(when):
    local = when.replace(tzinfo=timezone.utc).astimezone()
    yield from prompt(f"weekday-{local.weekday()}")
    yield from prompt(f"month-{local.month}")
    yield from prompt(f"day-{local.day}")
    thousands, remainder = divmod(local.year, 1000)
    hundreds, remainder = divmod(remainder, 100)
    if thousands:
        yield from prompt(f"number-{thousands}")
        yield from prompt("thousand")
    if hundreds:
        yield from prompt(f"number-{hundreds}")
        yield from prompt("hundred")
    if remainder:
        yield from prompt(f"number-{remainder}")
    yield from prompt("at")
    yield from prompt(f"number-{local.hour % 12 or 12}")
    if local.minute:
        if local.minute < 10:
            yield from prompt("oh")
        yield from prompt(f"number-{local.minute}")
    yield from prompt("am" if local.hour < 12 else "pm")


def _claim(connect, limit):
    conn = connect()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT id, trunk_id, destination FROM ops_wakeup_calls
                WHERE status='pending' AND scheduled_at<=UTC_TIMESTAMP()
                ORDER BY scheduled_at, id LIMIT %s
            """, (limit,))
            claimed = []
            for row in cursor.fetchall():
                cursor.execute(
                    "UPDATE ops_wakeup_calls SET status='calling' WHERE id=%s AND status='pending'",
                    (row[0],),
                )
                if cursor.rowcount:
                    claimed.append(row)
        conn.commit()
        return claimed
    finally:
        conn.close()


def _deliver(server, job):
    job_id, trunk, destination = job
    status = "failed"
    call = None
    try:
        if not enabled(server.connect_db):
            status = "pending"
            return
        overrides = {}
        target, number = routes.callback(server, trunk, destination, overrides)
        call = server.place_outbound_call(target, number, answer_timeout=30, cancel_event=server.stop_event, **overrides)
        if not call.answered:
            return
        next_send = time.monotonic()
        played = False
        for frame in prompt("alarm"):
            if server.stop_event.is_set() or not server.send_outbound_rtp_frame(call, frame):
                break
            played = True
            next_send += 0.02
            server.stop_event.wait(max(0, next_send - time.monotonic()))
        if played:
            status = "sent"
    except Exception as exc:
        print_developer_log(f"Wake-up call {job_id} failed ({type(exc).__name__})")
    finally:
        try:
            if call is not None:
                call.hangup()
        finally:
            with server.connect_db() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("UPDATE ops_wakeup_calls SET status=%s WHERE id=%s", (status, job_id))
                conn.commit()


def run_scheduler(server):
    ready = False
    running = set()
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="wake-up-call") as workers:
        while not server.stop_event.is_set():
            try:
                for finished in tuple(running):
                    if finished.done():
                        running.remove(finished)
                        finished.result()
                remaining = 4 - len(running)
                if remaining and enabled(server.connect_db):
                    if not ready:
                        ensure_schema(server.connect_db)
                        ready = True
                    for job in _claim(server.connect_db, remaining):
                        running.add(workers.submit(_deliver, server, job))
            except Exception as exc:
                print_developer_log(f"Wake-up scheduler check failed ({type(exc).__name__})")
            server.stop_event.wait(2)
