import logging
import re
import threading
import time
import uuid
from xml.etree import ElementTree as xml

from sip import provisioning


def message_target(template, groups):
    return str(template), frozenset(re.findall(r"[^.,\s]+", str(groups or "")))


class LineKeys:
    def __init__(self):
        self.lock = threading.Lock()
        self.subscriptions = {}
        self.broadcasts = {}

    def track(self, origin, number):
        if not provisioning.PHONE_KEY_ADDRESS.fullmatch(number):
            return None

        def started(broadcast_id):
            with self.lock:
                self.broadcasts[broadcast_id] = (str(origin), number.lower())

        return started

    def subscribe(self, server, headers, addr, transport, conn):
        get = lambda field: server.get_first(headers, field) or ""
        event = get("Event")
        if event.partition(";")[0].strip().lower() != "dialog":
            return server.build_response(headers, "489 Bad Event", extra_headers=["Allow-Events: dialog"])
        resource = server.sip_uri_from_header(get("To"))
        number = server.request_user_from_uri(resource).lower()
        if not provisioning.PHONE_KEY_ADDRESS.fullmatch(number):
            return server.build_response(headers, "404 Not Found")
        username = server.extract_username_from_auth(headers)
        if not username or not server.ip_allowed("SUBSCRIBE", addr[0], headers=headers, allow_ip=False):
            challenge = f'WWW-Authenticate: Digest realm="OpenPagingServer", nonce="{uuid.uuid4().hex}", algorithm=MD5, qop="auth"'
            return server.build_response(headers, "401 Unauthorized", extra_headers=[challenge])
        with server.lock:
            peer = server.registration_peers.get(username)
            valid = server.registrations.get(username, 0) > time.time()
        if not valid or not peer or peer[0]["host"] != addr[0]:
            return server.build_response(headers, "403 Forbidden")
        with server.connect_db() as db, db.cursor() as cur:
            cur.execute("SELECT id FROM `sip-trunks` WHERE username=%s AND prov_token IS NOT NULL", (username,))
            row = cur.fetchone()
            action = provisioning.resolve_phone_key(cur, row[0], number) if row else None
            if not action or action[1] == "panic":
                return server.build_response(headers, "404 Not Found")
        target_message = None
        if action[1].startswith("message:"):
            target_message = message_target(action[1].split(":", 1)[1], action[3])
        cid = get("Call-ID")
        target = server.sip_uri_from_header(get("Contact"))
        raw_expiry = get("Expires") or "3600"
        if not cid or not re.fullmatch(r"\d{1,10}", raw_expiry) or not re.fullmatch(r"sips?:[^\s<>]+", target, re.I):
            return server.build_response(headers, "400 Bad Request")
        expires = min(int(raw_expiry), 3600)
        route = dict(host=addr[0], port=addr[1], transport=transport)
        state = dict(conn=conn, send_lock=threading.Lock())
        ip, port = server.local_signaling_address(route, state)
        identifier = username, number
        supplied = re.search(r";\s*tag=([^;\s]+)", get("To"), re.I)
        with self.lock:
            old = self.subscriptions.get(identifier)
            if old and old["cid"] != cid:
                old = None
            if supplied and (not old or supplied[1] != old["tag"]):
                return server.build_response(headers, "481 Call/Transaction Does Not Exist")
            tag = old["tag"] if old else uuid.uuid4().hex[:12]
            self.subscriptions[identifier] = dict(
                key=(str(row[0]), number), message=target_message, cid=cid, event=event, resource=resource, target=target,
                source=get("To") if supplied else get("To")+";tag="+tag, destination=get("From"),
                tag=tag, ip=ip, port=port, route=route, state=state, expires=time.monotonic()+expires,
                version=old["version"] if old else 0, last=None, cancel=not expires)
        return server.build_response(headers, "200 OK", local_ip=ip, local_port=port, transport=transport,
                                     call_tag=tag, extra_headers=[f"Expires: {expires}", "Allow-Events: dialog"])

    def notify(self, server, sub, status, remaining):
        version = sub["version"]
        transport = sub["route"]["transport"]
        local = f'{sub["ip"]}:{sub["port"]}'
        root = xml.Element("dialog-info", xmlns="urn:ietf:params:xml:ns:dialog-info",
                           version=str(version), state="full", entity=sub["resource"])
        dialog = xml.SubElement(root, "dialog", id=sub["tag"],
                                direction="recipient" if status == "early" else "initiator")
        xml.SubElement(dialog, "state").text = status
        body = xml.tostring(root, encoding="unicode")
        subscription = f"active;expires={remaining}" if remaining else "terminated;reason=timeout"
        lines = [
            f'NOTIFY {sub["target"]} SIP/2.0',
            f"Via: SIP/2.0/{transport.upper()} {local};branch=z9hG4bK{uuid.uuid4().hex}{server.sip_via_params(transport)}",
            f'From: {sub["source"]}', f'To: {sub["destination"]}', f'Call-ID: {sub["cid"]}',
            f"CSeq: {version+1} NOTIFY", "Max-Forwards: 70", f'Event: {sub["event"]}',
            f"Subscription-State: {subscription}", f'Contact: <sip:{sub["key"][1]}@{local};transport={transport}>',
            "Content-Type: application/dialog-info+xml", f"Content-Length: {len(body.encode())}", "", body,
        ]
        server.send_trunk_payload(sub["state"], sub["route"], "\r\n".join(lines))

    def update(self, server):
        with self.lock:
            active = dict(self.broadcasts)
            subscriptions = list(self.subscriptions.items())
        if not subscriptions and not active:
            return
        with server.lock:
            calls = {(str(call.get("dialplan_origin")), str(call.get("user")).lower()):
                     getattr(call.get("session"), "stream_id", None)
                     for call in server.calls.values() if not call.get("early_media_status")}
            registered = {name for name, expiry in server.registrations.items() if expiry > time.time()}
        messages = {}
        busy = set(calls)
        ringing = set()
        if active or any(sub["message"] or calls.get(sub["key"]) for _, sub in subscriptions):
            from active_broadcast_store import broadcast_line_states
            states = broadcast_line_states()
            for bid, (template, groups, playing) in states.items():
                if template:
                    target = message_target(template, groups)
                    messages[target] = playing or messages.get(target, False)
                if bid in active:
                    (ringing if playing else busy).add(active[bid])
            ringing.update(key for key, stream in calls.items() if stream in states and states[stream][2])
            with self.lock:
                for bid in active.keys() - states.keys():
                    self.broadcasts.pop(bid, None)
        for identifier, sub in subscriptions:
            remaining = max(0, int(sub["expires"] - time.monotonic() + .999))
            if identifier[0] not in registered or sub["cancel"]:
                remaining = 0
            status = "terminated"
            if remaining:
                if sub["key"] in ringing or messages.get(sub["message"]):
                    status = "early"
                elif sub["key"] in busy or sub["message"] in messages:
                    status = "confirmed"
                if status == sub["last"]:
                    continue
            with self.lock:
                if self.subscriptions.get(identifier) is not sub:
                    continue
                if not remaining:
                    del self.subscriptions[identifier]
            try:
                self.notify(server, sub, status, remaining)
                sub["last"] = status
                sub["version"] += 1
            except OSError:
                with self.lock:
                    if self.subscriptions.get(identifier) is sub:
                        del self.subscriptions[identifier]

    def run(self, server):
        while not server.stop_event.wait(.25):
            try:
                self.update(server)
            except Exception:
                logging.exception("Line key notification failed")
