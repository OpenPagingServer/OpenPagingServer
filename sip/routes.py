import re
import time


def ensure_schema(cur):
    cur.execute("CREATE TABLE IF NOT EXISTS sip_outbound_routes ("
                "id INT AUTO_INCREMENT PRIMARY KEY, name VARCHAR(100) NOT NULL, patterns TEXT NOT NULL, "
                "trunk_id INT NOT NULL, partition_ids TEXT NOT NULL, priority INT NOT NULL DEFAULT 0, "
                "KEY trunk_idx(trunk_id)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
    cur.execute("SHOW COLUMNS FROM sip_outbound_routes LIKE 'caller_id'")
    if not cur.fetchone():
        cur.execute("ALTER TABLE sip_outbound_routes ADD caller_id VARCHAR(100) NULL")


def patterns(text):
    values = list(dict.fromkeys(str(text).upper().replace(",", " ").split()))
    if not values or len(values) > 100 or any(not re.fullmatch(r"\+?[0-9X*#]{0,100}\.?", value)
                                            or value == "+" for value in values):
        raise ValueError("Enter up to 100 dial patterns using digits, +, *, #, X and an optional trailing period.")
    return values


def accepts_prefix(pattern, number):
    prefix = pattern.rstrip(".")
    if len(number) > 101 or not all(a == b or a == "X" and b.isdigit() for a,b in zip(prefix, number)):
        return False
    return len(number) <= len(prefix) or (pattern.endswith(".") and number[len(prefix):].isdigit())


def matches(pattern, number):
    if not re.fullmatch(r"\+?[0-9*#]{1,100}", number) or not accepts_prefix(pattern, number):
        return False
    return len(number) >= len(pattern) if pattern.endswith(".") else len(number) == len(pattern)


def choices(cur, access):
    cur.execute("SELECT r.priority,r.id,r.trunk_id,r.patterns,r.partition_ids,r.caller_id FROM sip_outbound_routes r "
                "JOIN `sip-trunks` t ON t.id=r.trunk_id AND t.speaker_delay IS NULL ORDER BY r.priority DESC,r.id")
    allowed = set(access.split(",")) if access else None
    for priority, key, trunk, rules, partitions, caller_id in cur.fetchall():
        if allowed is None or allowed.intersection(partitions.split(",")):
            yield priority, trunk, rules.split(), caller_id


def device(cur, origin):
    cur.execute("SELECT t.name,src.extension,t.partition_ids,t.device_kind FROM `sip-trunks` t "
                "LEFT JOIN `endpoints-input-siptrunk` src ON src.speaker_id=t.id "
                "WHERE t.id=%s AND t.speaker_delay IS NOT NULL", (origin,))
    return cur.fetchone()


def origin_partitions(cur, origin):
    cur.execute("SELECT COALESCE(partition_ids,'') FROM `sip-trunks` WHERE id=%s", (origin,))
    row = cur.fetchone()
    return row[0] if row else None


def disa_options(argument):
    options = (argument or "").split(":")
    frequency = options[0] if options[0] in {"2600", "2400"} else ""
    return frequency, options == ["outbound"] or bool(frequency and options[1:] == ["outbound"])


def best(cur, access, number):
    for priority, trunk, rules, caller_id in choices(cur, access):
        if any(matches(rule, number) for rule in rules):
            return priority, trunk, caller_id
    return None


def callback(server, route, number, overrides=None):
    if not str(route).startswith("partition:"):
        return route, number
    partition = route.split(":",1)[1]
    with server.connect_db() as conn, conn.cursor() as cur:
        outbound = best(cur, partition, number)
        cur.execute("SELECT d.priority,t.id,t.username FROM `endpoints-input-siptrunk` d "
                    "LEFT JOIN `endpoints-input-siptrunk` p ON p.id=d.parent_id "
                    "JOIN `sip-trunks` t ON t.id=COALESCE(d.speaker_id,p.speaker_id) "
                    "WHERE d.partition_id=%s AND d.extension=%s AND t.speaker_delay IS NOT NULL "
                    "ORDER BY d.priority DESC,d.id", (partition,number))
        for priority, key, username in cur.fetchall():
            if outbound and outbound[0] > priority:
                break
            with server.lock:
                if username in server.registration_peers and server.registrations.get(username, 0) > time.time():
                    return str(key), username
    if outbound:
        if overrides is not None and outbound[2]:
            overrides["caller_id_number"] = outbound[2]
        return str(outbound[1]), number
    raise ValueError("No reachable wake-up destination")
