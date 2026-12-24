import importlib.util
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import struct
import threading
import time
from functools import lru_cache
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

import pymysql
import psutil


MULTICAST_FIRST = ipaddress.IPv4Address("239.192.10.0")
MULTICAST_LAST = ipaddress.IPv4Address("239.192.19.255")
MULTICAST_BLOCKS = (int(MULTICAST_LAST) - int(MULTICAST_FIRST) + 1) // 256 * 254


def reserved_multicast(ip):
    return ip.version == 4 and MULTICAST_FIRST <= ip <= MULTICAST_LAST


def multicast_block(block):
    if not 0 <= block < MULTICAST_BLOCKS:
        raise ValueError("Invalid provisioning multicast block")
    subnet, host = divmod(block, 254)
    return str(MULTICAST_FIRST + (subnet * 256 + host + 1))


def dial_patterns(db, access):
    from sip import routes
    with db.cursor(pymysql.cursors.Cursor) as cur:
        cur.execute("SELECT DISTINCT extension FROM `endpoints-input-siptrunk` "
                    "WHERE %s='' OR FIND_IN_SET(partition_id,%s)", (access, access))
        patterns = {str(number).replace("%23", "#") for number, in cur.fetchall() if number}
        for _, _, rules, _ in routes.choices(cur, access):
            patterns.update(rules)
        return sorted(patterns)


def private_address(value):
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    if ip.version == 6:
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        else:
            return ip in ipaddress.ip_network("fc00::/7")
    return any(ip in ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


@lru_cache(maxsize=64)
def load_templates(path, stamp):
    spec = importlib.util.spec_from_file_location("ops_provisioning_" + path.parent.parent.name, path)
    provider = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(provider)
    return provider.TEMPLATES


def templates():
    import endpoints
    packages = endpoints.discover_endpoint_modules(extract_if_trusted=True)
    if not packages:
        return {}
    try:
        enabled = endpoints.sip_query_all("SELECT dir,enabled FROM endpointmodulesloaded")
    except pymysql.err.ProgrammingError as exc:
        if exc.args[0] != 1146:
            raise
        endpoints.ensure_module_registry_table()
        enabled = []
    states = {r["dir"]: str(r["enabled"]).lower() == "true" for r in enabled}
    result = {}
    for name, info in packages.items():
        if not endpoints.endpoint_module_can_load(info) or not states.get(name, not states):
            continue
        path = Path(info["web_path"]) / "provisioning.py"
        if not path.is_file() or path.is_symlink():
            continue
        try:
            for key, template in load_templates(path, path.stat().st_mtime_ns).items():
                if not re.fullmatch("[a-zA-Z0-9_-]{1,48}", key) or template["kind"] not in ("phone","speaker","ata"):
                    continue
                template_id = f"prov_{name}_{key}"
                if template_id in result:
                    raise ValueError("Duplicate provisioning template identifier")
                result[template_id] = dict(template, module=name)
        except Exception:
            logging.exception("Cannot load provisioning templates for %s", name)
    return result


def urls(request, template):
    host = urlsplit(request.host_url).hostname
    if ":" in host:
        host = f"[{host}]"
    path = "phoneprov/" + template.get("profile_filename", "")
    label = escape(template.get("profile_label", "Phone provisioning URL"))
    instructions = escape(template.get("profile_instructions", "Use this directory as the provisioning server address."))
    return f"""<div class="grid"><span class="hint">{instructions}</span>
<label>{label}<input class="control" readonly onclick="this.select()" value="{escape(request.host_url + path)}"></label>
<label>TFTP {label}<input class="control" readonly onclick="this.select()" value="tftp://{escape(host)}:69/{escape(path)}"></label>
<span class="hint">Restrict provisioning to a trusted phone network. TFTP sends credentials in clear text.</span></div>"""


def neighbor_mac(peer):
    try:
        with open("/proc/net/arp") as entries:
            for line in entries:
                fields = line.split()
                if len(fields) >= 4 and fields[0] == peer and int(fields[2], 16) & 2:
                    return fields[3].replace(":", "").lower()
    except (OSError, ValueError):
        pass
    return ""


def fetch(connect, path, peer, head=False, web_root=None):
    match = re.fullmatch(r"/?(?:phoneprov/(?:([0-9a-f]{32})/)?)?([a-zA-Z0-9_-][a-zA-Z0-9._-]{0,190})", path)
    if not match:
        return
    token, filename = match.groups()
    shared = not token
    profile_base = (web_root or "").rstrip("/") + "/phoneprov/"
    mac = None
    if shared:
        if not private_address(peer):
            return
        found = re.search(r"[0-9a-f]{12}(?=[._-])", filename, re.I)
        if not found:
            for template in templates().values():
                if template.get("bootstrap"):
                    result = template["bootstrap"](filename, profile_base)
                    if result:
                        return result
            return
        mac = found.group().lower()
        neighbor = neighbor_mac(peer)
        if neighbor and neighbor != mac:
            return
    with connect() as db, db.cursor(pymysql.cursors.DictCursor) as cur:
        lookup = "prov_mac" if shared else "prov_token"
        cur.execute(f"SELECT prov_template,prov_slot,prov_token FROM `sip-trunks` WHERE {lookup}=%s",
                    (mac if shared else token,))
        ref = cur.fetchone()
        if not ref or not ref["prov_token"]:
            return
        token = ref["prov_token"]
        db.commit()
        template = templates().get(ref["prov_template"])
        if not template:
            return
        cur.execute("SELECT parameter,value FROM systemsettings WHERE parameter IN "
                    "('enable_secure_sip','enable_insecure_sip','secure_sip_port','insecure_sip_port','sidebar_logo_light')")
        settings = {item["parameter"]: item["value"] for item in cur.fetchall()}
        if str(settings.get("enable_secure_sip")) == "1":
            from sip.tls_config import installed_names
            settings["sip_tls_names"] = installed_names(cur)
        limit = template.get("slots", 0)
        if limit and ref["prov_slot"] is None:
            cur.execute("SELECT GET_LOCK('ops-provision-slot',10) AS acquired")
            if not cur.fetchone()["acquired"]:
                raise RuntimeError("Provisioning allocation busy")
        db.begin()
        cur.execute("SELECT id,name,username,password,partition_ids,answer_method,prov_mac,prov_config,prov_grace,prov_slot,prov_rotate_after,"
                    "prov_push AS push_secret,prov_root AS root_url,prov_peer,connected_server FROM `sip-trunks` "
                    "WHERE prov_token=%s AND prov_template=%s FOR UPDATE", (token, ref["prov_template"]))
        row = cur.fetchone()
        if not row:
            return
        if shared and not neighbor:
            bound = row["connected_server"] or row["prov_peer"]
            if bound and peer != bound:
                return
        if limit and row["prov_slot"] is None:
            cur.execute("SELECT prov_slot FROM `sip-trunks` WHERE prov_template=%s AND prov_slot IS NOT NULL", (ref["prov_template"],))
            used = {item["prov_slot"] for item in cur.fetchall()}
            row["prov_slot"] = next((slot for slot in range(limit) if slot not in used), None)
        previous = row.pop("password")
        rotate_after = row.pop("prov_rotate_after")
        rotate = not previous or (rotate_after is not None and time.time() >= rotate_after)
        grace = json.loads(row.pop("prov_grace") or "{}")
        row["peer"] = peer
        row["root_url"] = row["root_url"] or ""
        root = row["root_url"] if not web_root or web_root.startswith("tftp:") else web_root
        row["file_base"] = root.rstrip("/") + "/phoneprov/"
        row["profile_base"] = profile_base if web_root else row["file_base"]
        if not shared:
            row["file_base"] += token + "/"
        row["push_secret"] = row["push_secret"] or secrets.token_hex(16)
        generated = None

        def password():
            nonlocal generated
            if generated is None:
                if template.get("dialplan"):
                    row["dial_patterns"] = dial_patterns(db, row["partition_ids"] or "")
                generated = secrets.token_hex(16) if rotate else previous
            return generated

        result = template["render"](row, filename, settings, password)
        if result and generated and not head:
            audio = row.get("provisioned_audio")
            target = profile_target(template, row["prov_config"], settings)
            cur.execute("UPDATE `sip-trunks` SET prov_peer=%s,prov_slot=%s,prov_audio=%s,prov_sip_target=%s,"
                        "prov_sync_user=NULL,prov_sync_due=NULL WHERE id=%s",
                        (peer,row["prov_slot"],json.dumps(audio) if audio else None,target,row["id"]))
            now = time.time()
            grace = {value: expiry for value, expiry in grace.items() if expiry > now}
            if previous and rotate:
                expires = min(now + 120, rotate_after + 86400)
                if expires > now:
                    grace[previous] = expires
            cur.execute("UPDATE `sip-trunks` SET password=%s,prov_grace=%s,prov_grace_until=%s,prov_push=%s,"
                        "prov_rotate_after=%s WHERE id=%s",
                        (generated, json.dumps(grace) if grace else None, int(max(grace.values()))+1 if grace else None,
                         row["push_secret"], int(now)+86400 if rotate or rotate_after is None else rotate_after, row["id"]))
        db.commit()
        return result


def transfer(connect, stop, packet, peer, slots):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(peer)
            sock.settimeout(1)
            parts = packet[2:].split(b"\0")
            if packet[:2] != b"\0\1" or len(parts) < 3 or parts[1].lower() != b"octet":
                sock.send(b"\0\5\0\4Read only, octet mode\0")
                return
            result = fetch(connect, parts[0].decode("ascii", "replace"), peer[0],
                           web_root=f"tftp://{sock.getsockname()[0]}:69/")
            if not result:
                sock.send(b"\0\5\0\1Not found\0")
                return
            data = result[0]
            for block in range(1, len(data)//512 + 2):
                chunk = struct.pack("!HH", 3, block) + data[(block-1)*512:block*512]
                for attempt in range(4):
                    if stop.is_set():
                        return
                    sock.send(chunk)
                    try:
                        if sock.recv(516) == struct.pack("!HH", 4, block):
                            break
                    except socket.timeout:
                        continue
                else:
                    return
    except OSError:
        return
    except Exception:
        logging.exception("Phone provisioning failed")
    finally:
        slots.release()


def serve_tftp(connect, stop, address=("0.0.0.0", 69)):
    slots = threading.BoundedSemaphore(12)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
        try:
            listener.bind(address)
        except OSError:
            logging.exception("Cannot listen for phone provisioning on UDP %s", address[1])
            return
        listener.settimeout(.5)
        while not stop.is_set():
            try:
                packet, peer = listener.recvfrom(1024)
            except socket.timeout:
                continue
            if packet[:2] in (b"\0\1", b"\0\2") and slots.acquire(False):
                threading.Thread(target=transfer, args=(connect, stop, packet, peer, slots), daemon=True).start()

def local_interfaces():
    networks = []
    stats = psutil.net_if_stats()
    for name, addresses in psutil.net_if_addrs().items():
        if name not in stats or not stats[name].isup:
            continue
        for addr in addresses:
            if addr.family != socket.AF_INET or not addr.netmask or addr.ptp:
                continue
            interface = ipaddress.IPv4Interface((addr.address, addr.netmask))
            if not interface.ip.is_loopback:
                networks.append(interface)
    return sorted(networks, key=lambda item: item.network.prefixlen, reverse=True)


def audio_groups(rows, modules, peers):
    unicast, groups = [], {}
    interfaces = None
    providers = None
    for row in rows:
        if not row.get("prov_audio"):
            unicast.append(row)
            continue
        if providers is None:
            providers = templates()
        template = providers.get(row["prov_template"], {})
        provider = template.get("module")
        plan = json.loads(row["prov_audio"])
        mode = plan.get("delivery")
        if mode not in ("auto", "multicast"):
            unicast.append(row)
            continue
        if not hasattr(modules.get(provider), "start_provisioned_audio"):
            if mode == "auto":
                unicast.append(row)
            continue
        if interfaces is None:
            try:
                interfaces = local_interfaces()
            except (OSError, ValueError, psutil.Error):
                interfaces = []
        address = peers.get(row["username"])
        if not address:
            continue
        peer = ipaddress.ip_address(address)
        interface = next((item for item in interfaces if peer in item.network and
                          peer not in (item.network.network_address,item.network.broadcast_address)), None)
        if interface is None and mode == "auto":
            unicast.append(row)
            continue
        groups.setdefault(provider, []).append(dict(plan, id=row["id"], interface=str(interface.ip) if interface else None))
    return unicast, groups


def dialplan_snapshot(db):
    with db.cursor(pymysql.cursors.Cursor) as cur:
        cur.execute("SELECT id,prov_token,username,partition_ids,prov_template FROM `sip-trunks` "
                    "WHERE prov_token IS NOT NULL AND password IS NOT NULL ORDER BY id")
        phones = cur.fetchall()
    if not phones:
        return {}
    providers = templates()
    patterns = {}
    result = {}
    for key, token, username, access, provider in phones:
        template = providers.get(provider, {})
        if not (template.get("dialplan") and template.get("check_sync")):
            continue
        access = access or ""
        if access not in patterns:
            patterns[access] = dial_patterns(db, access)
        result[key, token] = username, patterns[access]
    return result


def profile_target(template, raw, settings):
    from sip.tls_config import covered
    if not template.get("sip_target"):
        return None
    config = json.loads(raw)
    transport, port = template["sip_target"](config, settings)
    matched = transport == "TLS" and covered(config.get("host"), settings.get("sip_tls_names", ()))
    return f"{transport}:{port}:{int(matched)}"


def queue_sip_changes(server, settings):
    providers = templates()
    if not providers:
        return
    with server.connect_db() as db, db.cursor(pymysql.cursors.DictCursor) as cur:
        cur.execute("SELECT id,prov_template,prov_config,prov_token,prov_sip_target FROM `sip-trunks` "
                    "WHERE prov_token IS NOT NULL AND password IS NOT NULL AND password<>''")
        for row in cur.fetchall():
            template = providers.get(row["prov_template"], {})
            if not template.get("check_sync"):
                continue
            try:
                target = profile_target(template, row["prov_config"], settings)
            except (ValueError, TypeError, KeyError):
                logging.warning("Invalid provisioning settings for device %s", row["id"])
                continue
            if target and target != row["prov_sip_target"]:
                cur.execute("UPDATE `sip-trunks` SET prov_sync_due=0,prov_sync_user=COALESCE(prov_sync_user,username) "
                            "WHERE id=%s AND prov_token=%s AND NOT (prov_sip_target <=> %s)",
                            (row["id"], row["prov_token"], target))
        db.commit()


def sync_dialplans(server):
    with server.lock:
        online = set(server.registration_peers)
    if not online:
        return
    targets = []
    with server.connect_db() as db, db.cursor(pymysql.cursors.Cursor) as cur:
        cur.execute("SELECT t.id,t.username,t.prov_sync_user,t.prov_token,t.prov_template FROM `sip-trunks` t "
                    "WHERE t.prov_sync_due<=UNIX_TIMESTAMP() AND t.prov_token IS NOT NULL "
                    "AND NOT EXISTS (SELECT 1 FROM `sip-trunks` other "
                    "WHERE other.username=t.prov_sync_user AND other.id<>t.id AND t.username<>t.prov_sync_user)")
        for key, username, previous, token, provider in cur.fetchall():
            target = username if username in online else previous
            if target not in online:
                continue
            cur.execute("UPDATE `sip-trunks` SET prov_sync_due=UNIX_TIMESTAMP()+60 "
                        "WHERE id=%s AND prov_token=%s AND prov_sync_due<=UNIX_TIMESTAMP()", (key, token))
            if cur.rowcount:
                targets.append((key, target, provider))
            if len(targets) >= 32:
                break
        if targets:
            db.commit()
    providers = templates() if targets else {}
    for key, username, provider in targets:
        try:
            template = providers.get(provider, {})
            if template.get("check_sync"):
                server.notify_check_sync(username, template.get("sync_event", "check-sync"))
        except (ValueError, OSError):
            logging.warning("Could not send dialplan check-sync to device %s", key)


def request_sync(key):
    from endpoints import connect_endpoint_ipc, recv_line
    from srv.plugin_sip import TOKEN_ENV
    token = os.getenv(TOKEN_ENV)
    if not token:
        raise ValueError("SIP runtime unavailable.")
    try:
        with connect_endpoint_ipc(timeout=5) as conn:
            conn.sendall(f"PROVISION_SYNC {token} {int(key)}\n".encode())
            result = json.loads(recv_line(conn))
    except (OSError, ValueError) as exc:
        raise ValueError("Could not reach the SIP runtime.") from exc
    if not result.get("ok"):
        raise ValueError(result.get("error") or "Could not notify the device.")


def handle_sync(conn, parts):
    from endpoints import send_ipc_json, sip_query_all
    from srv.plugin_sip import runtime_token
    from sip.index import sip_server
    if not runtime_token or len(parts) != 3 or not secrets.compare_digest(runtime_token,parts[1]):
        send_ipc_json(conn, {"ok":False})
        return
    try:
        rows = sip_query_all("SELECT username,prov_template FROM `sip-trunks` WHERE id=%s AND speaker_delay IS NOT NULL", (int(parts[2]),))
        template = templates().get(rows[0]["prov_template"], {}) if rows else {}
        if not template.get("check_sync"):
            raise ValueError("This device does not support reprovisioning.")
        sip_server.notify_check_sync(rows[0]["username"], template.get("sync_event", "check-sync"))
    except (ValueError,OSError) as exc:
        send_ipc_json(conn, {"ok":False, "error":str(exc)})
    else:
        send_ipc_json(conn, {"ok":True})
