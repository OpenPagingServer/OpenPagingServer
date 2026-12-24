import ipaddress
import os
import ssl
import time
from functools import lru_cache

import pymysql


def hostname_matches(pattern, hostname):
    pattern = str(pattern or "").lower().rstrip(".")
    hostname = str(hostname or "").lower().rstrip(".")
    if pattern.startswith("*."):
        return hostname.endswith(pattern[1:]) and hostname.count(".") == pattern.count(".")
    return bool(pattern and pattern == hostname)


def covered(host, names):
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return any(hostname_matches(name, host) for name in names)
    return False


@lru_cache(maxsize=64)
def certificate_info(cert, key, cert_stamp, key_stamp):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key, password=b"")
    details = ssl._ssl._test_decode_cert(cert)
    names = [value for kind, value in details.get("subjectAltName", ()) if kind == "DNS"]
    if not names:
        names = [value for rdn in details.get("subject", ()) for kind, value in rdn if kind == "commonName"]
    return ssl.cert_time_to_seconds(details["notBefore"]), ssl.cert_time_to_seconds(details["notAfter"]), tuple(names)


def installed_names(cur):
    try:
        cur.execute("SELECT certificate_path, private_key_path FROM certificates")
    except pymysql.err.ProgrammingError as exc:
        if exc.args[0] == 1146:
            return ()
        raise
    return valid_names(cur.fetchall())


def valid_names(records):
    now = time.time()
    result = []
    for row in records:
        cert = row.get("certificate_path")
        key = row.get("private_key_path")
        if not cert or not key:
            continue
        try:
            start, end, names = certificate_info(cert, key, os.stat(cert).st_mtime_ns, os.stat(key).st_mtime_ns)
        except (OSError, ValueError, KeyError):
            continue
        if start <= now < end:
            result.extend(names)
    return tuple(result)
