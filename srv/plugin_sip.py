import base64
import hmac
import json
import os
import re
import threading


TOKEN_ENV = "OPS_PLUGIN_SIP_TOKEN"
runtime_token = ""
CALL_SLOTS = threading.BoundedSemaphore(4)
CALL_LOCK = threading.Lock()
ACTIVE_CALLS = {}


def dispatch(package, method, command):
    from endpoints import SIP_DIALPLAN_TABLE, ensure_siptrunks_schema, sip_query_all, sip_trunk_output_choices

    operation = command["op"]
    if operation == "sip.trunks":
        return [{"id": row["id"], "name": row["name"]} for row in sip_trunk_output_choices()[:100]]
    if operation == "sip.triggers":
        ensure_siptrunks_schema()
        return sip_query_all(f"""SELECT id, name, extension, partition_id, priority, `group` AS groups, trigger
                                FROM `{SIP_DIALPLAN_TABLE}` WHERE parent_id IS NULL ORDER BY id LIMIT 100""")
    if operation != "sip.call.status" and method != "POST":
        raise ValueError("This SIP operation requires a plugin form action.")
    if operation == "sip.trigger.create":
        return create_trigger(command)
    return call_runtime(package, command)


def create_trigger(command):
    from endpoints import (
        SIP_DIALPLAN_TABLE, ensure_siptrunks_schema, get_dict_db_connection,
        sip_clean_groups, sip_dialplan_trigger, sip_fetch_groups, sip_fetch_messages,
    )

    name = str(command.get("name") or "").strip()
    extension = str(command.get("extension") or "").strip()
    kind = command.get("kind")
    passcode = str(command.get("passcode") or "").strip().upper()
    if not name or len(name) > 255 or not re.fullmatch(r"[0-9*#]{1,100}", extension):
        raise ValueError("Enter a name and a valid SIP extension.")
    if not isinstance(kind, str) or kind not in {"page", "message", "panic", "playstream", "#testtone", "#echotest", "disa"}:
        raise ValueError("Choose a valid SIP trigger type.")
    if passcode and not re.fullmatch(r"[0-9A-D]{1,64}", passcode):
        raise ValueError("The SIP trigger passcode must contain only digits and A–D.")
    if passcode and kind == "panic":
        raise ValueError("Panic triggers do not support passcodes.")
    groups = ""
    if kind in {"page", "message", "panic"}:
        selected = command.get("groups")
        valid = {str(row["id"]) for row in sip_fetch_groups()}
        if (not isinstance(selected, list) or not selected
                or not all(isinstance(item, str) and item in valid for item in selected)):
            raise ValueError("Choose valid recipient group IDs.")
        groups = sip_clean_groups(selected)
        if len(groups) > 255:
            raise ValueError("Too many SIP trigger groups.")
    message_id = str(command.get("message_id") or "").strip()
    if kind == "message" and message_id not in {str(row["id"]) for row in sip_fetch_messages()}:
        raise ValueError("Choose an existing message template.")
    play_stream_kind = str(command.get("play_stream_kind") or "network").strip()
    play_stream_source = str(command.get("play_stream_source") or "").strip()
    trigger = sip_dialplan_trigger(
        kind, message_id, play_stream_kind=play_stream_kind, play_stream_source=play_stream_source,
    )
    ensure_siptrunks_schema()
    connection = get_dict_db_connection()
    try:
        with connection.cursor() as cur:
            cur.execute(
                f"""INSERT INTO `{SIP_DIALPLAN_TABLE}` (name, extension, `group`, trigger, passcode)
                    SELECT %s, %s, %s, %s, %s FROM DUAL
                    WHERE NOT EXISTS (
                        SELECT 1 FROM `{SIP_DIALPLAN_TABLE}` WHERE partition_id=1 AND priority=0 AND extension IN (%s, %s)
                    )""",
                (name, extension, groups or None, trigger, passcode or None, extension, extension.replace("#", "%23")),
            )
            if not cur.rowcount:
                raise ValueError("That SIP extension already exists.")
            trigger_id = cur.lastrowid
        connection.commit()
        return {"id": trigger_id, "extension": extension}
    finally:
        connection.close()


def call_runtime(package, command):
    from endpoints import connect_endpoint_ipc, recv_line

    token = os.environ.get(TOKEN_ENV)
    if not token:
        raise ValueError("The plugin SIP runtime is unavailable.")
    request = {"owner": [package.key, package.digest], "command": command}
    encoded = base64.b64encode(json.dumps(request, separators=(",", ":")).encode())
    if len(encoded) > 4096:
        raise ValueError("The SIP call request is too large.")
    try:
        with connect_endpoint_ipc(timeout=30) as connection:
            connection.sendall(b"PLUGIN_SIP " + token.encode("ascii") + b" " + encoded + b"\n")
            response = json.loads(recv_line(connection))
    except (OSError, ValueError) as exc:
        raise ValueError("Could not reach the plugin SIP runtime.") from exc
    if not response["ok"]:
        raise ValueError(response["error"])
    return response["result"]


def handle_ipc(connection, parts):
    from endpoints import decode_ipc_json_token, send_ipc_json

    if len(parts) != 3 or not runtime_token or not hmac.compare_digest(parts[1].encode(), runtime_token.encode()):
        send_ipc_json(connection, {"ok": False, "error": "Unauthorized SIP runtime request."})
        return
    try:
        request = decode_ipc_json_token(parts[2])
        result = control_call(tuple(request["owner"]), request["command"])
    except (ValueError, OSError) as exc:
        send_ipc_json(connection, {"ok": False, "error": str(exc)[:300]})
    else:
        send_ipc_json(connection, {"ok": True, "result": result})


def control_call(owner, command):
    from sip.index import sip_server

    operation = command["op"]
    if operation == "sip.call":
        return start_call(sip_server, owner, command)
    if operation not in {"sip.call.status", "sip.call.hangup"}:
        raise ValueError("Unknown SIP call operation.")
    call_id = str(command.get("id") or "")
    with CALL_LOCK:
        entry = ACTIVE_CALLS.get(call_id)
    if not entry or entry[0] != owner:
        raise ValueError("This plugin has no active call with that ID.")
    call = entry[1]
    if operation == "sip.call.hangup":
        call.hangup()
    return {"id": call_id, "state": "ended" if call.finished_event.is_set() else "answered"}


def start_call(server, owner, command):
    trunk_id = str(command.get("trunk_id") or "")
    number = str(command.get("number") or "")
    if not re.fullmatch(r"[0-9]{1,10}", trunk_id) or not re.fullmatch(r"\+?[0-9*#]{1,64}", number):
        raise ValueError("Choose a configured SIP trunk and enter a valid dial number.")
    duration = command.get("duration", 10)
    if type(duration) is not int or not 1 <= duration <= 60:
        raise ValueError("Call duration must be between 1 and 60 seconds.")
    if not CALL_SLOTS.acquire(blocking=False):
        raise ValueError("The plugin SIP call limit has been reached.")
    call = None
    try:
        call = server.place_outbound_call(trunk_id, number, answer_timeout=10)
        if not call.answered or call.failed:
            raise ValueError(call.failure_reason or "The SIP call was not answered.")
        with CALL_LOCK:
            ACTIVE_CALLS[call.call_id] = (owner, call)
        threading.Thread(target=finish_call, args=(call, duration), daemon=True).start()
    except BaseException:
        try:
            if call is not None:
                with CALL_LOCK:
                    ACTIVE_CALLS.pop(call.call_id, None)
                call.hangup()
        finally:
            CALL_SLOTS.release()
        raise
    return {"id": call.call_id, "state": "answered"}


def finish_call(call, duration):
    try:
        if not call.finished_event.wait(duration):
            call.hangup()
    finally:
        with CALL_LOCK:
            ACTIVE_CALLS.pop(call.call_id, None)
        CALL_SLOTS.release()
