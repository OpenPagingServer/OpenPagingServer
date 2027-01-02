"""Local control channel and virtual SIP trunk for FreePBX."""

import json
import os
import re
import secrets
import socket
import threading
from pathlib import Path


MODULE = "freepbx"
PARTITION = "FreePBX"
TRUNK = "freepbx"
ORIGIN_PREFIX = "freepbx:"
SOCKET = Path("/run/openpagingserver/freepbx.sock")
CREDENTIALS = Path("/var/lib/openpagingserver/freepbx-trunk.json")
NUMBER = re.compile(r"[0-9*#]{1,32}")
SOURCE = re.compile(r"[0-9]{1,32}")
SOURCE_URI = re.compile(r"ops-([0-9]{1,32})-([0-9*#]{1,32})")
inventory = {}
policies = {}
caller_names = {}
credentials = None


def enabled():
    return os.environ.get("FREEPBX", "").strip().lower() == "true"


def virtual_trunk():
    if not enabled() or credentials is None:
        return None
    return {
        "id": TRUNK, "name": "FreePBX", "auth": "USERPASS",
        "trunk_type": "INBOUND_AUTH", "outbound_nat": "off",
        "ipaddr": "127.0.0.1", **credentials,
    }


def load_credentials():
    try:
        with CREDENTIALS.open(encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        value = {"username": "ops-" + secrets.token_hex(12), "password": secrets.token_hex(32)}
        fd = os.open(CREDENTIALS, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle)
        return value


def access_for(origin):
    return policies.get(str(origin).removeprefix(ORIGIN_PREFIX), ())


def inbound_caller(source):
    name = " ".join(caller_names.get(source, "").splitlines()).strip()
    return {"cid": source, "cnam": name, "sender": name or source}


def directory(cursor):
    cursor.execute("SELECT id,name FROM sip_partitions WHERE name<>%s ORDER BY id", (PARTITION,))
    partitions = [{"id": str(key), "name": name} for key, name in cursor.fetchall()]
    cursor.execute(
        "SELECT DISTINCT d.extension,d.partition_id FROM `endpoints-input-siptrunk` d "
        "JOIN sip_partitions p ON p.id=d.partition_id WHERE p.name<>%s ORDER BY d.extension,d.partition_id",
        (PARTITION,),
    )
    routes = [
        {"number": number, "partition": str(partition)}
        for raw, partition in cursor.fetchall()
        if (number := str(raw).replace("%23", "#")) and NUMBER.fullmatch(number)
    ]
    cursor.execute(
        "SELECT parameter,value FROM systemsettings WHERE parameter IN "
        "('webserver_http_port','insecure_sip_port','enable_insecure_sip')"
    )
    settings = dict(cursor.fetchall())
    sip_port = int(settings.get("insecure_sip_port") or 5060) if settings.get("enable_insecure_sip", "1") == "1" else 0
    return {
        "partitions": partitions, "routes": routes, "sip_port": sip_port,
        "web_port": int(settings.get("webserver_http_port") or 80),
    }


def sync(request, connect_db):
    global inventory, policies, caller_names
    with connect_db() as conn, conn.cursor() as cursor:
        config = directory(cursor)
    if request["action"] == "sync":
        endpoints = {}
        access = {}
        names = {}
        available = {row["id"] for row in config["partitions"]}
        for row in request["extensions"]:
            number = row["number"]
            if not SOURCE.fullmatch(number):
                continue
            names[number] = str(row["name"])[:255] if row["name"] is not None else number
            mode = row["access"]
            if mode == "all":
                access[number] = None
            elif mode == "custom":
                access[number] = tuple(sorted(available.intersection(row["partitions"])))
            if row["available"]:
                endpoints["ext-" + number] = {
                    "name": names[number], "address": number, "type": "Extension",
                    "message": bool(row["message"]),
                }
        for row in request["groups"]:
            number = row["number"]
            if NUMBER.fullmatch(number):
                endpoints["page-" + number] = {
                    "name": str(row["name"])[:255], "address": number, "type": "Page Group",
                    "message": bool(row["message"]),
                }
        inventory, policies, caller_names = endpoints, access, names
    return config if request["action"] == "directory" else {**config, **credentials}


def start(connect_db, log):
    if not enabled():
        return

    import grp
    from websockets.sync.server import unix_serve

    global credentials
    credentials = load_credentials()
    SOCKET.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    SOCKET.unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(str(SOCKET))
        os.chown(SOCKET, -1, grp.getgrnam("asterisk").gr_gid)
        SOCKET.chmod(0o660)
        listener.listen()

        def handle(connection):
            try:
                request = json.loads(connection.recv(timeout=3))
                if request["action"] not in {"directory", "sync"}:
                    raise ValueError("Unknown command")
                connection.send(json.dumps({"ok": True, **sync(request, connect_db)}, ensure_ascii=True))
            except Exception as exc:
                log(f"FreePBX synchronization failed ({type(exc).__name__})")
                connection.send('{"ok":false,"error":"FreePBX synchronization failed"}')

        server = unix_serve(handle, sock=listener, max_size=2**20, compression=None,
                            origins=[None], open_timeout=3, close_timeout=1)
    except Exception:
        listener.close()
        SOCKET.unlink(missing_ok=True)
        raise
    threading.Thread(target=server.serve_forever, name="FreePBX IPC", daemon=True).start()
