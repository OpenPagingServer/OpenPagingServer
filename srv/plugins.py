"""Signed plugin packages, consent, and the WebAssembly host ABI."""
import hashlib
import io
import ipaddress
import json
import re
import socket
import sqlite3
import ssl
import subprocess
import tarfile
import tempfile
import time
import xml.etree.ElementTree as ET
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from threading import BoundedSemaphore
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from srv import developer_mode_enabled, plugin_audio, print_developer_log

MAX_PLUGIN_DATABASE_BYTES = 2 * 1024 * 1024
MAX_JSON = 64 * 1024
MAX_BROADCAST_AUDIO_BYTES = 24 * 1024
MAX_BROADCAST_VENDOR_BYTES = 8192
MAX_ICON = 128 * 1024
DEV_DIR = Path("/var/lib/openpagingserver/devplugin")
PERMISSIONS = {
    "local_network": ("Local network access", True, False),
    "internet": ("Internet access", True, False),
    "sip": ("Use and manage telephony (SIP) features", True, False),
    "broadcast_view": ("View broadcasts", True, False),
    "broadcast_manage": ("Send broadcasts", True, False),
    "assets": ("Download and create assets", True, False),
    "usb": ("Accessing USB Devices", True, False),
    "sound_card": ("Using sound cards", True, False),
    "code_patches": ("Fully modify functionally across all of Open Paging Server", False, True),
    "filesystem": ("Full file system access", False, True),
    "sql": ("Full SQL database access", False, True),
    "shell": ("Shell access", False, True),
}
LEGACY_BROADCAST_PERMISSIONS = {"groups_view", "broadcast_send"}
PAGE_ROLES = {"admin", "user", "receiver", "guest"}
DANGEROUS_WARNING = (
    "WARNING! This is a dangerous permission to grant. DO NOT ENABLE IF YOU DON'T FULLY "
    "TRUST THE MODULE AND KNOW HOW IT WORKS. If you can't think of any reason to enable "
    "this permission, you probably don't need it."
)
CODE_PATCH_WARNING = (
    "WARNING! Allowing this permission will allow the plugin to change the code of Open Paging Server. "
    "Do not allow until you have reviewed what this plugin does in full."
)
IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]{0,47}")
LOCAL_NETWORKS = tuple(map(ipaddress.ip_network, (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
)))
RUN_SLOTS = BoundedSemaphore(2)
SIP_CONTROL_GRANT = "sip.control.v1"


@dataclass(frozen=True)
class Package:
    key: str
    digest: str
    name: str
    version: str
    signer: str
    storage_id: str
    permissions: dict
    pages: dict
    wasm: bytes
    user_permissions: dict = field(default_factory=dict)
    page_access: dict = field(default_factory=dict)
    sidebar: dict = field(default_factory=dict)
    icon: bytes = b""
    developer: str = ""
    description: str = ""
    icon_name: str = ""
    icon_color: str = ""
    scheduled: bool = False
    unlisted_pages: frozenset = field(default_factory=frozenset)
    audio: dict = field(default_factory=dict)
    usb_devices: frozenset = field(default_factory=frozenset)
    usb_all: bool = False
    patches: dict = field(default_factory=dict)
    widgets: dict = field(default_factory=dict)
    widget_access: dict = field(default_factory=dict)
    minimum_ops_version: str = ""


def manifest_roles(node, default):
    roles = frozenset(node.get("roles", default).split())
    if not roles or not roles <= PAGE_ROLES:
        raise ValueError("Plugin page roles must be admin, user, receiver, or guest.")
    return roles


def package_info(data, dev=False):
    from endpoints import load_pem_certs, validate_tar_member, verify_bundle_signature

    if not data:
        raise ValueError("The plugin package is empty.")
    files = {}
    seen = set()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r|gz") as archive:
        for member in archive:
            name = validate_tar_member(member)
            if (name in seen or not (member.isfile() or member.isdir()) or member.issparse()
                    or not re.fullmatch(r"[a-zA-Z0-9_. -]+(?:/[a-zA-Z0-9_. -]+)*", name)):
                raise ValueError("Invalid or duplicate plugin archive member.")
            seen.add(name)
            if member.isfile():
                with archive.extractfile(member) as stream:
                    files[name] = stream.read()

    signer = "Developer mode"
    signer_key = b"developer"
    if not dev or any(name.startswith((".signature/", "signature/")) for name in files):
        with tempfile.NamedTemporaryFile(suffix=".opsplugin", delete=False) as handle:
            path = Path(handle.name)
            handle.write(data)
        try:
            signature = verify_bundle_signature(path)
        finally:
            path.unlink()
        if not signature["trusted"]:
            raise ValueError("The plugin must have a valid signature from a trusted certificate.")
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        signer = signature["signature_label"]
        signer_key = load_pem_certs(files[".signature/cert.pem"])[0].public_key().public_bytes(
            Encoding.DER, PublicFormat.SubjectPublicKeyInfo)

    return package_from_files(files, dev, signer, signer_key, hashlib.sha256(data).hexdigest())


def parse_manifest(manifest):
    if len(manifest) > 16384 or b"<!" in manifest or b"\0" in manifest:
        raise ValueError("Invalid plugin manifest.")
    return ET.fromstring(manifest.decode("utf-8"))


def font_awesome_name(node):
    if "icon" not in node.attrib:
        return ""
    name = node.get("icon").removeprefix("fa-")
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", name):
        raise ValueError("Enter a valid Font Awesome Solid icon name.")
    return name


def sidebar_image_name(item):
    name = item.get("icon-file", "")
    if name and not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_. -]{0,95}\.png", name):
        raise ValueError("A sidebar icon-file must name a PNG at the plugin root.")
    return name


def validate_icon(image, name):
    header = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"
    width = int.from_bytes(image[16:20], "big")
    height = int.from_bytes(image[20:24], "big")
    if not (24 <= len(image) <= MAX_ICON and image.startswith(header)
            and 1 <= width <= 512 and 1 <= height <= 512):
        raise ValueError(f"Plugin {name} must be a PNG up to 512 × 512 pixels and 128 KiB.")
    return image


def audio_declarations(root):
    declarations = {}
    for item in root.findall("./audio/clip"):
        name, path = item.get("id", ""), item.get("file", "")
        if (not IDENTIFIER.fullmatch(name) or name in declarations or len(declarations) >= 30
                or not re.fullmatch(r"audio/(?:[a-zA-Z0-9_-]{1,32}/){0,3}[a-zA-Z0-9_-]{1,64}\.mp3", path)):
            raise ValueError("Plugin audio clips need a unique ID and an MP3 file under audio/.")
        declarations[name] = (path, item.get("label", "")[:100] or name, font_awesome_name(item))
    return declarations


def usb_declarations(root, permissions):
    sections = root.findall("./usb")
    if "usb" not in permissions:
        if sections:
            raise ValueError("A USB allowlist requires the usb permission.")
        return frozenset(), False
    if len(sections) != 1:
        raise ValueError("Declare one USB allowlist or explicitly request all USB devices.")
    section = sections[0]
    mode = section.get("access", "allowlist")
    if mode == "all" and not len(section):
        if permissions["usb"] != "optional":
            raise ValueError("Access to all USB devices must be optional.")
        return frozenset(), True
    if mode != "allowlist" or not 1 <= len(section) <= 32:
        raise ValueError("List between 1 and 32 USB vendor and product ID pairs.")
    devices = set()
    for item in section:
        vendor, product = item.get("vendor", ""), item.get("product", "")
        if (item.tag != "device" or len(item) or not re.fullmatch(r"[0-9a-fA-F]{4}", vendor)
                or not re.fullmatch(r"[0-9a-fA-F]{4}", product)):
            raise ValueError("USB device entries require four-digit hexadecimal vendor and product IDs.")
        pair = (int(vendor, 16), int(product, 16))
        if pair in devices:
            raise ValueError("The USB allowlist contains a duplicate device.")
        devices.add(pair)
    return frozenset(devices), False


def patch_declarations(root):
    paths = []
    for item in root.findall("./patches/patch"):
        path = item.get("file", "")
        if (not re.fullmatch(r"patches/[A-Za-z0-9_-][A-Za-z0-9_.-]{0,89}\.patch", path)
                or path in paths or len(paths) >= 16):
            raise ValueError("Declare up to 16 unique .patch files under patches/.")
        paths.append(path)
    return paths


def package_from_files(files, dev, signer, signer_key, digest):
    root = parse_manifest(files.get("manifest.xml", b""))
    plugin_id = root.get("id", "")
    if root.tag != "plugin" or root.get("api") != "1" or not IDENTIFIER.fullmatch(plugin_id):
        raise ValueError("The manifest requires a plugin ID and API version 1.")

    minimum = root.get("minimum-ops-version", "").strip()
    if minimum:
        from srv.web.package_upload import minimum_ops_version_message

        message = minimum_ops_version_message(minimum)
        if message:
            raise ValueError(message)

    permissions = {}
    declared_permissions = set()
    for item in root.findall("./permissions/permission"):
        permission = item.get("id")
        mode = item.get("mode")
        if (permission not in PERMISSIONS and permission not in LEGACY_BROADCAST_PERMISSIONS
                and permission != "system_info"
                or permission in declared_permissions or mode not in {"required", "optional"}):
            raise ValueError("The manifest contains an invalid or duplicate permission.")
        declared_permissions.add(permission)
        if permission == "system_info":
            continue
        current = "broadcast_manage" if permission in LEGACY_BROADCAST_PERMISSIONS else permission
        if permissions.get(current) != "required":
            permissions[current] = mode

    usb_devices, usb_all = usb_declarations(root, permissions)
    patch_paths = patch_declarations(root)
    if patch_paths and "code_patches" not in permissions:
        raise ValueError("Packaged patches require the code_patches permission.")
    if permissions.get("code_patches") == "required":
        raise ValueError("The code_patches permission must be optional.")
    patches = {}
    for path in patch_paths:
        contents = files.get(path, b"")
        if not contents or b"\0" in contents:
            raise ValueError(f"Plugin patch {path} must be a nonempty patch file.")
        patches[Path(path).name] = contents

    user_permissions = {}
    for item in root.findall("./user-permissions/permission"):
        permission = item.get("id", "")
        if not IDENTIFIER.fullmatch(permission) or permission in user_permissions:
            raise ValueError("Invalid or duplicate plugin user permission.")
        user_permissions[permission] = item.get("label", "")[:100] or permission

    pages = {}
    page_access = {}
    unlisted_pages = set()
    for item in root.findall("./pages/page"):
        slug = item.get("id", "")
        if not IDENTIFIER.fullmatch(slug) or slug in pages:
            raise ValueError("The manifest contains an invalid or duplicate page.")
        pages[slug] = item.get("title", "")[:100] or slug
        if item.get("listed") == "false":
            unlisted_pages.add(slug)
        permission = item.get("permission")
        if permission and permission not in user_permissions:
            raise ValueError("A plugin page references an undeclared user permission.")
        page_access[slug] = (manifest_roles(item, "admin"), permission)

    widgets = {}
    widget_access = {}
    for item in root.findall("./widgets/widget"):
        slug = item.get("id", "")
        if not IDENTIFIER.fullmatch(slug) or slug in widgets:
            raise ValueError("The manifest contains an invalid or duplicate widget.")
        widgets[slug] = item.get("title", "")[:100] or slug
        permission = item.get("permission")
        if permission and permission not in user_permissions:
            raise ValueError("A plugin widget references an undeclared user permission.")
        widget_access[slug] = (manifest_roles(item, "admin"), permission)

    sidebar = {}
    for item in root.findall("./sidebar/item"):
        slug = item.get("page", "")
        if slug not in pages or slug in sidebar:
            raise ValueError("A sidebar item must reference a unique plugin page.")
        page_roles, _ = page_access[slug]
        roles = manifest_roles(item, " ".join(page_roles))
        if not roles <= page_roles:
            raise ValueError("Sidebar roles must be allowed by the linked page.")
        image_name = sidebar_image_name(item)
        glyph = font_awesome_name(item)
        if glyph and image_name:
            raise ValueError("A sidebar item accepts one icon-file or one Font Awesome icon name.")
        artwork = validate_icon(files.get(image_name, b""), image_name) if image_name else glyph
        sidebar[slug] = (item.get("label", "")[:100] or pages[slug], roles, artwork)

    wasm = files.get("plugin.wasm", b"")
    if not wasm.startswith(b"\0asm") or not (pages or widgets):
        raise ValueError("A plugin must include plugin.wasm and declare at least one page or widget.")
    icon_name = font_awesome_name(root)
    icon_color = root.get("icon-color", "")
    if icon_color and (not icon_name or not re.fullmatch(r"#[0-9a-fA-F]{6}", icon_color)):
        raise ValueError("A plugin icon-color requires a Font Awesome icon and a six-digit hex color.")
    icon = validate_icon(files["icon.png"], "icon.png") if "icon.png" in files and not icon_name else b""
    scheduled = root.get("scheduled") == "true"
    if scheduled and permissions.get("broadcast_manage") != "required":
        raise ValueError("Scheduled plugins must require Send broadcasts.")
    audio = {}
    for name, (path, label, glyph) in audio_declarations(root).items():
        clip = files.get(path, b"")
        if (not 4 <= len(clip) <= plugin_audio.MAX_CLIP_BYTES
                or not (clip.startswith(b"ID3") or (clip[0] == 0xFF and clip[1] & 0xE0 == 0xE0))):
            raise ValueError(f"Plugin audio {path} must be an MP3 up to 512 KiB.")
        audio[name] = plugin_audio.AudioClip(label, glyph, clip)
    key = "dev:" + plugin_id if dev else plugin_id
    storage_id = hashlib.sha256(key.encode("ascii") + b"\0" + signer_key).hexdigest()
    return Package(key, digest, root.get("name", "")[:100] or plugin_id,
                   root.get("version", "")[:48], signer, storage_id, permissions, pages, wasm,
                   user_permissions, page_access, sidebar, icon=icon,
                   developer=root.get("developer", "")[:100].strip(),
                   description=root.get("description", "")[:500].strip(),
                   icon_name=icon_name, icon_color=icon_color, scheduled=scheduled,
                   unlisted_pages=frozenset(unlisted_pages), audio=audio,
                   usb_devices=usb_devices, usb_all=usb_all, patches=patches,
                   widgets=widgets, widget_access=widget_access, minimum_ops_version=minimum)


@lru_cache(maxsize=1)
def ensure_schema():
    from srv.web.app import execute, query_one

    execute("""CREATE TABLE IF NOT EXISTS ops_plugins (
        plugin_id VARCHAR(52) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
        digest CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        bundle LONGBLOB NULL,
        grants TEXT NULL
    ) ENGINE=InnoDB""")
    bundle = query_one("SHOW COLUMNS FROM ops_plugins LIKE 'bundle'")
    if bundle and bundle["Type"].lower() == "mediumblob":
        execute("ALTER TABLE ops_plugins MODIFY COLUMN bundle LONGBLOB NULL")
    execute("""CREATE TABLE IF NOT EXISTS ops_plugin_audio (
        digest CHAR(64) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
        owner_id CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        clip_id VARCHAR(48) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        label VARCHAR(100) NOT NULL,
        contents MEDIUMBLOB NOT NULL
    ) ENGINE=InnoDB""")
    execute("""CREATE TABLE IF NOT EXISTS ops_plugin_broadcast_receipts (
        broadcast_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY
    ) ENGINE=InnoDB""")
    execute("""CREATE TABLE IF NOT EXISTS ops_plugin_databases (
        storage_id CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        database_id VARCHAR(48) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        contents MEDIUMBLOB NULL,
        PRIMARY KEY (storage_id, database_id)
    ) ENGINE=InnoDB""")
    execute("""CREATE TABLE IF NOT EXISTS ops_plugin_user_grants (
        plugin_id VARCHAR(52) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        digest CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        principal VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        permission VARCHAR(48) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        PRIMARY KEY (plugin_id, digest, principal, permission),
        INDEX (principal)
    ) ENGINE=InnoDB""")


def read_dev(path):
    if path.is_dir():
        folder = path
        files = {}
        digest = hashlib.sha256(b"OPS-DEV-PLUGIN-DIRECTORY-V1\0")
        def read_file(name, limit=None):
            path = folder / name
            if path.is_symlink() or any(parent.is_symlink() for parent in path.parents if parent != folder and folder in parent.parents) or not path.is_file():
                raise ValueError(f"The developer plugin folder requires a regular {name} file.")
            with path.open("rb") as stream:
                data = stream.read() if limit is None else stream.read(limit + 1)
            if limit is not None and len(data) > limit:
                raise ValueError(f"{name} exceeds the developer plugin size limit.")
            files[name] = data
            digest.update(hashlib.sha256(data).digest())

        read_file("manifest.xml", 16384)
        read_file("plugin.wasm")
        root = parse_manifest(files["manifest.xml"])
        icons = {name for item in root.findall("./sidebar/item") if (name := sidebar_image_name(item))}
        card_icon = folder / "icon.png"
        if card_icon.exists() or card_icon.is_symlink():
            icons.add("icon.png")
        for name in sorted(icons, key=lambda name: (name != "icon.png", name)):
            read_file(name, MAX_ICON)
        for name in sorted({path for path, _, _ in audio_declarations(root).values()}):
            read_file(name, plugin_audio.MAX_CLIP_BYTES)
        for name in patch_declarations(root):
            read_file(name)
        return package_from_files(files, True, "Developer mode", b"developer", digest.hexdigest())
    return package_info(path.read_bytes(), dev=True)


def discover_dev_packages(wanted=None):
    candidates = {}
    errors = []
    if not DEV_DIR.is_dir():
        return {}, errors
    for path in sorted(DEV_DIR.iterdir()):
        if path.is_symlink():
            continue
        folder = path.is_dir()
        if not folder and not (path.suffix.lower() == ".opsplugin" and path.is_file()):
            continue
        try:
            package = read_dev(path)
        except (ValueError, OSError, ET.ParseError, tarfile.TarError, EOFError) as exc:
            errors.append(f"{path.name}: {exc}")
            continue
        if wanted is None or package.key in wanted:
            candidates.setdefault(package.key, []).append((folder, path.name, package))

    packages = {}
    for key, entries in candidates.items():
        preferred = [entry for entry in entries if entry[0]] or entries
        if len(preferred) > 1:
            names = ", ".join(entry[1] for entry in preferred)
            errors.append(f"{key}: multiple developer plugins declare this manifest ID ({names}).")
            continue
        packages[key] = preferred[0][2]
    return packages, errors


def load(plugin_id):
    from srv.web.app import query_one

    dev = plugin_id.startswith("dev:")
    slug = plugin_id.removeprefix("dev:")
    if not IDENTIFIER.fullmatch(slug) or (dev and not developer_mode_enabled()):
        return None, None
    ensure_schema()
    state = query_one("SELECT digest, bundle, grants FROM ops_plugins WHERE plugin_id=%s", (plugin_id,))
    try:
        if dev:
            packages, _ = discover_dev_packages({plugin_id})
            package = packages.get(plugin_id)
        else:
            if not state or not state["bundle"]:
                return None, None
            package = package_info(state["bundle"])
            if package.digest != state["digest"]:
                return None, None
    except (ValueError, OSError, ET.ParseError, tarfile.TarError, EOFError):
        return None, None
    return (package, state) if package and package.key == plugin_id else (None, None)


def catalog(enabled_only=False):
    from srv.web.app import query_all

    ensure_schema()
    rows = query_all("SELECT plugin_id, digest, bundle, grants FROM ops_plugins"
                     + (" WHERE grants IS NOT NULL" if enabled_only else ""))
    states = {row["plugin_id"]: row for row in rows}
    packages = {}
    errors = []
    for row in rows:
        if row["bundle"] is None:
            continue
        try:
            package = package_info(row["bundle"])
            if package.key != row["plugin_id"] or package.digest != row["digest"]:
                raise ValueError("Stored plugin identity does not match its package.")
            packages[package.key] = package
        except (ValueError, OSError, ET.ParseError, tarfile.TarError, EOFError) as exc:
            errors.append(f'{row["plugin_id"]}: {exc}')
    if developer_mode_enabled():
        wanted = {key for key in states if key.startswith("dev:")} if enabled_only else None
        if wanted is None or wanted:
            developer_packages, developer_errors = discover_dev_packages(wanted)
            packages.update(developer_packages)
            errors.extend(developer_errors)
    return packages, states, errors


def upload(data, *, marketplace_id=None):
    from srv.web.app import execute

    package = package_info(data)
    if marketplace_id is not None and package.key != marketplace_id:
        raise ValueError("The plugin ID does not match the original Marketplace package.")
    validate_plugin(package)
    ensure_schema()
    execute("""INSERT INTO ops_plugins (plugin_id, digest, bundle)
        VALUES (%s, %s, %s) ON DUPLICATE KEY UPDATE
        grants=IF(digest=VALUES(digest), grants, NULL), digest=VALUES(digest), bundle=VALUES(bundle)""",
        (package.key, package.digest, data))
    return package.key


def uninstall(plugin_id, digest):
    from srv.web.app import db

    if not IDENTIFIER.fullmatch(plugin_id):
        raise ValueError("Only installed plugin packages can be uninstalled.")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Invalid plugin package version.")
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cursor:
            deleted = cursor.execute(
                "DELETE FROM ops_plugins WHERE plugin_id=%s AND digest=%s AND bundle IS NOT NULL",
                (plugin_id, digest),
            )
            if not deleted:
                raise ValueError("The plugin was removed or changed. Reload the page before continuing.")
            cursor.execute("DELETE FROM ops_plugin_user_grants WHERE plugin_id=%s", (plugin_id,))
        conn.commit()


def required_permissions(package):
    return {key for key, mode in package.permissions.items()
            if mode == "required" and PERMISSIONS[key][1]}


def dangerous_permission(package, key):
    return PERMISSIONS[key][2] or (key == "usb" and package.usb_all)


def active_grants(package, state):
    if not state or state["digest"] != package.digest or state["grants"] is None:
        return None
    grants = frozenset(json.loads(state["grants"])) - {"system_info"}
    declared_grants = grants - {SIP_CONTROL_GRANT}
    if not required_permissions(package) <= declared_grants <= package.permissions.keys():
        return None
    if SIP_CONTROL_GRANT in grants and "sip" not in declared_grants:
        return None
    return grants


def user_principals(user):
    from srv.web.app import is_admin_user, is_receiver_user

    role = "admin" if is_admin_user(user) else "receiver" if is_receiver_user(user) else "user"
    return role, (f"role:{role}", f"user:{user.get('id', '')}")


def normalize_ldap_permission_keys(values):
    if not isinstance(values, list):
        return []
    pattern = r"(?:dev:)?[a-z][a-z0-9_-]{0,47}/[0-9a-f]{64}/[a-z][a-z0-9_-]{0,47}"
    return sorted({value for value in values if isinstance(value, str) and re.fullmatch(pattern, value)})


def user_grants(user, *, include_role=True):
    from srv.web.app import query_all

    ensure_schema()
    _, principals = user_principals(user)
    grants = {(row["plugin_id"], row["digest"], row["permission"]) for row in query_all(
        "SELECT plugin_id, digest, permission FROM ops_plugin_user_grants WHERE principal IN (%s,%s)",
        principals if include_role else (principals[1], principals[1]),
    )}
    if include_role and user.get("auth_provider") in {"ldap", "oidc", "saml"}:
        keys = normalize_ldap_permission_keys(json.loads(user.get("ldap_plugin_permissions") or "[]"))
        grants.update(tuple(key.split("/")) for key in keys)
    return grants


def page_allowed(package, slug, role, grants):
    roles, permission = package.page_access.get(slug, ({"admin"}, None))
    return role == "admin" or (
        role in roles and (not permission or (package.key, package.digest, permission) in grants))


def widget_allowed(package, slug, role, grants):
    if slug not in package.widgets:
        return False
    roles, permission = package.widget_access[slug]
    return role == "admin" or (
        role in roles and (not permission or (package.key, package.digest, permission) in grants))


def user_permission_packages():
    packages, states, _ = catalog(enabled_only=True)
    return sorted(
        (p for p in packages.values() if p.user_permissions and active_grants(p, states.get(p.key)) is not None),
        key=lambda p: (p.name.casefold(), p.key),
    )


def user_permission_changes(packages, scopes, selections):
    return [
        (package.key, package.digest, permission, f"{package.key}/{package.digest}/{permission}" in selections)
        for package in packages
        if f"{package.key}/{package.digest}" in scopes
        for permission in package.user_permissions
    ]


def save_user_permission_changes(user_id, changes):
    from srv.web.app import execute_many

    principal = f"user:{user_id}"
    execute_many(
        ("""INSERT IGNORE INTO ops_plugin_user_grants
            (plugin_id, digest, principal, permission)
            SELECT plugin_id, digest, %s, %s FROM ops_plugins
            WHERE plugin_id=%s AND digest=%s AND grants IS NOT NULL""" if enabled else
         """DELETE FROM ops_plugin_user_grants WHERE plugin_id=%s AND digest=%s AND principal=%s AND permission=%s""",
         (principal, permission, plugin_id, digest) if enabled else (plugin_id, digest, principal, permission))
        for plugin_id, digest, permission, enabled in changes
    )


def set_consent(package, grants, confirmed):
    from srv.web.app import execute

    if grants is not None:
        if not required_permissions(package) <= grants <= package.permissions.keys():
            raise ValueError("Select only declared permissions and include all required permissions.")
        if any(dangerous_permission(package, key) and key not in confirmed for key in grants):
            raise ValueError("Confirm each dangerous permission before enabling it.")
        validate_plugin(package)
        if "sip" in grants:
            grants = grants | {SIP_CONTROL_GRANT}
    serialized = json.dumps(sorted(grants)) if grants is not None else None
    if package.key.startswith("dev:"):
        execute("""INSERT INTO ops_plugins (plugin_id, digest, grants) VALUES (%s, %s, %s)
            ON DUPLICATE KEY UPDATE digest=VALUES(digest), grants=VALUES(grants)""",
            (package.key, package.digest, serialized))
    else:
        execute("UPDATE ops_plugins SET grants=%s WHERE plugin_id=%s AND digest=%s",
                (serialized, package.key, package.digest))


def validate_plugin(package):
    try:
        import wasmtime
    except ImportError as exc:
        raise ValueError("The Wasmtime plugin runtime is not installed.") from exc
    try:
        compile_plugin(package)
    except wasmtime.WasmtimeError as exc:
        raise ValueError("The plugin contains an invalid WebAssembly module.") from exc


def compile_plugin(package):
    import wasmtime

    config = wasmtime.Config()
    config.consume_fuel = True
    config.wasm_threads = False
    engine = wasmtime.Engine(config)
    module = wasmtime.Module(engine, package.wasm)
    i32 = wasmtime.ValType.i32()

    def function_type(value, count):
        return isinstance(value, wasmtime.FuncType) and value.params == [i32] * count and value.results == [i32]

    exports = {item.name: item.type for item in module.exports}
    if (not isinstance(exports.get("memory"), wasmtime.MemoryType)
            or not function_type(exports.get("ops_buffer"), 0)
            or not function_type(exports.get("ops_handle"), 1)):
        raise ValueError("Invalid WebAssembly exports for plugin API 1.")
    for item in module.imports:
        if (item.module, item.name) != ("ops", "call") or not function_type(item.type, 4):
            raise ValueError("Plugins can only import ops.call from the host.")
    return engine, module


def encode(value):
    def convert(item):
        if isinstance(item, bytes):
            import base64
            return {"base64": base64.b64encode(item).decode("ascii")}
        return str(item)

    return json.dumps(value, ensure_ascii=False, default=convert, allow_nan=False).encode()


def run(package, grants, event, *, administrator=True):
    import wasmtime
    from srv.web.app import query_one

    if not RUN_SLOTS.acquire(blocking=False):
        raise ValueError("The plugin runtime is busy.")
    try:
        engine, module = compile_plugin(package)
        store = wasmtime.Store(engine)
        store.set_fuel(5_000_000)
        store.set_limits(memory_size=16 * 1024 * 1024, table_elements=4096, memories=1, tables=1)
        linker = wasmtime.Linker(engine)
        calls_left = 12
        ready = False

        def host_call(caller, start, length, output, capacity):
            nonlocal calls_left
            memory = caller.get("memory")
            if not ready or memory is None or calls_left <= 0:
                return -1
            calls_left -= 1
            size = memory.data_len(caller)
            if not (0 <= length <= MAX_JSON and 0 <= start <= size - length
                    and 0 <= capacity <= MAX_JSON and 0 <= output <= size - capacity):
                return -1
            try:
                state = query_one("SELECT digest, grants FROM ops_plugins WHERE plugin_id=%s", (package.key,))
                if (active_grants(package, state) != grants
                        or (package.key.startswith("dev:") and not developer_mode_enabled())):
                    raise ValueError("Plugin consent has changed.")
                command = json.loads(memory.read(caller, start, start + length))
                if event["method"] == "TICK" and command["op"] not in {
                    "time.now", "time.local", "storage.read", "broadcasts.custom",
                }:
                    raise ValueError("This host operation is unavailable during scheduled execution.")
                if not administrator and command["op"] not in {
                    "time.now", "time.local", "system.info", "storage.read", "storage.write",
                }:
                    raise ValueError("This host operation requires an administrator.")
                result = encode({"ok": True, "result": call(package, grants, event["method"], command)})
            except Exception as exc:
                result = encode({"ok": False, "error": str(exc)[:512]})
            if len(result) > capacity:
                return -1
            memory.write(caller, result, output)
            return len(result)

        i32 = wasmtime.ValType.i32()
        linker.define_func("ops", "call", wasmtime.FuncType([i32] * 4, [i32]), host_call, access_caller=True)
        exports = linker.instantiate(store, module).exports(store)
        memory = exports["memory"]
        start = exports["ops_buffer"](store)
        payload = encode(event)
        if len(payload) > MAX_JSON or not 0 <= start <= memory.data_len(store) - MAX_JSON:
            raise ValueError("Invalid plugin buffer.")
        memory.write(store, payload, start)
        ready = True
        length = exports["ops_handle"](store, len(payload))
        if not 0 <= length <= MAX_JSON:
            raise ValueError("Invalid plugin response length.")
        result = json.loads(memory.read(store, start, start + length))
        if not isinstance(result, dict):
            raise ValueError("A plugin page must return a JSON object.")
        return result
    finally:
        RUN_SLOTS.release()


def sql_result(cursor):
    if not cursor.description:
        return {"affected": cursor.rowcount}
    rows = cursor.fetchmany(51)
    return {"columns": [item[0] for item in cursor.description],
            "rows": rows[:50], "truncated": len(rows) > 50}


def private_query(package, command, read_only):
    from srv.web.app import db

    database = command.get("database", "main")
    if not isinstance(database, str) or not IDENTIFIER.fullmatch(database):
        raise ValueError("Invalid private database name.")
    connection = db()
    try:
        with connection.cursor() as cursor:
            key = (package.storage_id, database)
            if not read_only:
                cursor.execute("INSERT IGNORE INTO ops_plugin_databases (storage_id, database_id) VALUES (%s,%s)", key)
            cursor.execute("""SELECT contents FROM ops_plugin_databases
                WHERE storage_id=%s AND database_id=%s""" + ("" if read_only else " FOR UPDATE"), key)
            row = cursor.fetchone()
            with tempfile.TemporaryDirectory() as directory:
                file = Path(directory) / "data.sqlite"
                if row and row["contents"]:
                    file.write_bytes(row["contents"])
                with closing(sqlite3.connect(file)) as local:
                    if not hasattr(local, "setlimit"):
                        raise ValueError("Private SQL storage requires Python 3.11 or later.")
                    local.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_PLUGIN_DATABASE_BYTES)
                    local.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 128)
                    local.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 64)
                    local.execute("PRAGMA temp_store=MEMORY")
                    local.execute("PRAGMA trusted_schema=OFF")
                    local.execute("PRAGMA max_page_count=512")
                    deadline = time.monotonic() + 0.3
                    local.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
                    write_ops = {
                        sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
                        sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_DROP_TABLE,
                        sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_DROP_INDEX,
                        sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_REINDEX,
                    }

                    def authorize(action, first, second, schema, trigger):
                        if action in {sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE}:
                            return sqlite3.SQLITE_OK
                        if action == sqlite3.SQLITE_FUNCTION and second not in {"load_extension", "readfile", "writefile"}:
                            return sqlite3.SQLITE_OK
                        if not read_only and action in write_ops and schema in {"main", None}:
                            return sqlite3.SQLITE_OK
                        return sqlite3.SQLITE_DENY

                    local.isolation_level = None
                    local.set_authorizer(authorize)
                    result = sql_result(local.execute(command["sql"], command.get("params", [])))
                if not read_only:
                    contents = file.read_bytes()
                    if len(contents) > MAX_PLUGIN_DATABASE_BYTES:
                        raise ValueError("Private database size limit reached.")
                    cursor.execute("""UPDATE ops_plugin_databases SET contents=%s
                        WHERE storage_id=%s AND database_id=%s""", (contents, *key))
        connection.commit()
        return result
    finally:
        connection.close()


def network_permission(address):
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    if any(address in network for network in LOCAL_NETWORKS):
        return "local_network"
    if address.is_global and not address.is_multicast and not getattr(address, "scope_id", None):
        return "internet"
    raise ValueError("The network address is outside the supported ranges.")


def network_exchange(command, grants):
    address = ipaddress.ip_address(command["address"])
    require(grants, network_permission(address))
    port = int(command["port"])
    payload = command.get("data", "").encode()
    with socket.create_connection((str(address), port), timeout=2) as connection:
        if command.get("tls") is True:
            context = ssl.create_default_context()
            with context.wrap_socket(connection, server_hostname=command.get("hostname") or str(address)) as secured:
                if payload:
                    secured.sendall(payload)
                return secured.recv(16384)
        if payload:
            connection.sendall(payload)
        return connection.recv(16384)


def require(grants, permission):
    if permission not in grants:
        raise ValueError(f"Permission required: {permission}")


def call(package, grants, method, command):
    from srv.web.app import create_broadcast, db, query_all

    operation = command["op"]
    if operation == "time.now":
        return datetime.now(timezone.utc).isoformat()
    if operation == "time.local":
        return local_time(command)
    if operation == "broadcasts.media.validate":
        require(grants, "broadcast_manage")
        if method != "POST":
            raise ValueError("Media validation requires a plugin form submission.")
        broadcast_media(command, package=package)
        return True
    if operation == "broadcasts.custom":
        require(grants, "broadcast_manage")
        if method not in {"POST", "TICK"} or (method == "TICK" and not package.scheduled):
            raise ValueError("Custom broadcasts require a form submission or scheduled execution.")
        return custom_broadcast(package, command, require_key=method == "TICK")
    if operation == "system.info":
        from endpoints import endpoint_system_info
        return {"site_name": endpoint_system_info("site_name"),
                "product_name": endpoint_system_info("product_name")}
    if operation == "storage.read":
        return private_query(package, command, read_only=True)
    if operation == "broadcasts.list":
        require(grants, "broadcast_view")
        return query_all("""SELECT id, name, shortmessage, issued, priority, delivery
            FROM broadcasts ORDER BY issued DESC LIMIT 25""")
    if operation == "groups.list":
        require(grants, "broadcast_manage")
        limit = command.get("limit", 100)
        if type(limit) is not int or not 1 <= limit <= 300:
            raise ValueError("Group list limit must be between 1 and 300.")
        return query_all("SELECT id, name FROM `groups` ORDER BY name LIMIT %s", (limit,))
    if operation == "sip.outputs":
        require(grants, "sip")
        from endpoints import sip_fetch_output_rows, sip_output_row_name
        return [{"id": row["id"], "name": sip_output_row_name(row)}
                for row in sip_fetch_output_rows()[:100]]
    if operation in {"sip.trunks", "sip.triggers", "sip.trigger.create", "sip.call", "sip.call.status", "sip.call.hangup"}:
        from srv.plugin_sip import dispatch

        require(grants, "sip")
        if SIP_CONTROL_GRANT not in grants:
            raise ValueError("Save the plugin's SIP permission again to authorize call and trigger access.")
        return dispatch(package, method, command)
    if method != "POST":
        raise ValueError("This operation requires a plugin form action.")
    if operation == "storage.write":
        return private_query(package, command, read_only=False)
    if operation == "network.exchange":
        return network_exchange(command, grants)
    if operation in {"assets.create", "assets.download"}:
        from srv.plugin_assets import create_asset

        require(grants, "assets")
        return create_asset(command, grants)
    if operation in {"usb.list", "usb.control", "usb.read", "usb.write"}:
        from srv.plugin_usb import usb_call

        require(grants, "usb")
        return usb_call(package, command)
    if operation in {"sound.list", "sound.record", "sound.play"}:
        from srv.plugin_sound import sound_call

        require(grants, "sound_card")
        return sound_call(command)
    if operation == "sip.probe":
        require(grants, "sip")
        from endpoints import service_monitor_probe_sip, sip_fetch_output_row, sip_trunk_servers
        row = sip_fetch_output_row(command["id"])
        if not row:
            raise ValueError("Unknown SIP output.")
        servers = sip_trunk_servers({"servers_json": row["trunk_servers_json"], "ipaddr": row["trunk_ipaddr"]})
        server = next((item for item in servers if item["transport"] == "udp"), None)
        if not server:
            raise ValueError("This SIP output has no configured UDP server.")
        reachable, detail = service_monitor_probe_sip(
            server["outbound_proxy"] or server["server"], server["port"], 2)
        return {"reachable": reachable, "detail": detail}
    if operation == "broadcasts.send":
        require(grants, "broadcast_manage")
        groups = command["groups"]
        if (not isinstance(groups, list) or not 1 <= len(groups) <= 20
                or not all(isinstance(group, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", group)
                           for group in groups)):
            raise ValueError("Select valid recipient group IDs.")
        if not broadcast_groups_exist(groups):
            raise ValueError("Select valid recipient group IDs.")
        if (when := broadcast_schedule_time(command)) is not None:
            return schedule_template_broadcast(package, command["template"], groups, when)
        return create_broadcast(command["template"], ".".join(groups), f"Plugin {package.name}"[:100])
    if operation == "sql.query":
        require(grants, "sql")
        connection = db()
        try:
            with connection.cursor() as cursor:
                cursor.execute(command["sql"], command.get("params", []))
                result = sql_result(cursor)
            connection.commit()
            return result
        finally:
            connection.close()
    if operation == "filesystem.read":
        require(grants, "filesystem")
        with Path(command["path"]).open("rb") as stream:
            return stream.read(16384)
    if operation == "filesystem.write":
        require(grants, "filesystem")
        return Path(command["path"]).write_text(command["text"], encoding="utf-8")
    if operation == "shell.run":
        require(grants, "shell")
        args = command["args"]
        if not isinstance(args, list) or not args or not all(isinstance(arg, str) for arg in args):
            raise ValueError("Provide a program and arguments.")
        return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=5, check=False).returncode
    raise ValueError("Unknown plugin operation.")


def local_time(command):
    zone_name = command.get("zone")
    if not isinstance(zone_name, str) or not 1 <= len(zone_name) <= 64:
        raise ValueError("Enter an IANA time zone such as America/Los_Angeles.")
    try:
        zone = timezone.utc if zone_name == "UTC" else ZoneInfo(zone_name)
        stamp = command.get("at")
        moment = datetime.now(timezone.utc) if stamp is None else datetime.fromtimestamp(stamp, timezone.utc)
    except (ZoneInfoNotFoundError, TypeError, ValueError, OverflowError, OSError) as exc:
        raise ValueError("Enter a valid time zone and timestamp.") from exc
    local = moment.astimezone(zone)
    return {
        "unix": int(moment.timestamp()),
        "calendar_day": (local.date() - datetime(1970, 1, 1).date()).days,
        "display": local.strftime("%a, %b %d, %Y %H:%M %Z"),
        "time": local.strftime("%H:%M %Z"),
        "date": local.strftime("%a, %b %d, %Y"),
    }


def broadcast_asset_available(path, kind):
    extensions = {".wav", ".mp3", ".ogg"} if kind == "audio" else {".png", ".jpg", ".bmp"}
    max_name = 100 if kind == "icon" else 255
    return (len(path.name) <= max_name and path.suffix.lower() in extensions and not path.is_symlink()
            and path.is_file() and not any(char in path.name for char in ":/\\"))


def broadcast_asset_names(kind):
    from srv.web.app import iter_asset_files

    return [path.name for path in iter_asset_files() if broadcast_asset_available(path, kind)]


def broadcast_audio_entries(entries, *, package=None, clips=None):
    from srv.web.app import ASSET_DIR
    from tts import decode_silence_token, decode_tts_token, encode_tts_token, tts_payload_from_voice_id, tts_voice_id_for_payload

    if not isinstance(entries, list) or len(entries) > 12 or not all(isinstance(item, str) for item in entries):
        raise ValueError("Choose up to 12 audio blocks.")
    if sum(len(item.encode("utf-8")) for item in entries) > MAX_BROADCAST_AUDIO_BYTES:
        raise ValueError("The broadcast audio sequence is too large.")
    result = []
    for item in entries:
        if item.startswith(plugin_audio.CLIP_PREFIX):
            clip_id = item.removeprefix(plugin_audio.CLIP_PREFIX)
            clip = package.audio.get(clip_id) if package is not None else None
            if clip is None:
                raise ValueError("Choose an audio clip declared by this plugin.")
            reference = plugin_audio.clip_reference(package.storage_id, clip_id, clip)
            if clips is not None:
                clips[reference] = clip
            result.append(reference)
        elif decode_silence_token(item):
            result.append(item)
        elif payload := decode_tts_token(item):
            if payload["engine"] == "google":
                raise ValueError("Choose an installed offline TTS voice.")
            voice_id = tts_voice_id_for_payload(payload)
            if not voice_id:
                raise ValueError("The selected offline TTS voice is unavailable.")
            if len(payload["text"]) > 4096:
                raise ValueError("A TTS block can contain up to 4096 characters.")
            result.append(encode_tts_token(tts_payload_from_voice_id(voice_id, payload["text"])))
        else:
            if not item or len(item) > 255 or any(char in item for char in "\0:/\\"):
                raise ValueError("Choose local audio, an offline TTS voice, or a silence block.")
            if not broadcast_asset_available(ASSET_DIR / item, "audio"):
                raise ValueError("The selected audio file is unavailable.")
            result.append(item)
    return result


def broadcast_media(command, *, package=None, clips=None):
    from srv.web.app import ASSET_DIR
    from tts import join_audio_entries

    media = {"audio": join_audio_entries(broadcast_audio_entries(command.get("audio", []), package=package, clips=clips))}
    for kind in ("icon", "image"):
        file = command.get(kind, "")
        if file == "":
            media[kind] = ""
            continue
        if not isinstance(file, str) or len(file) > 255 or any(char in file for char in "\0:/\\"):
            raise ValueError("Choose media files from the local Assets library.")
        path = ASSET_DIR / file
        if not broadcast_asset_available(path, kind):
            raise ValueError(f"The selected {kind} file is unavailable.")
        from srv.web.pages.messages.form_common import message_icon_asset_metadata

        metadata = message_icon_asset_metadata(path, image=kind == "image")
        if not metadata.get("supported"):
            raise ValueError(metadata.get("reason") or "Unsupported image file.")
        media[kind] = file
    return media

def broadcast_groups_exist(groups):
    from srv.web.app import query_all

    placeholders = ",".join(["%s"] * len(groups))
    valid = {str(row["id"]) for row in query_all(
        f"SELECT id FROM `groups` WHERE id IN ({placeholders})", groups)}
    return set(groups) <= valid


def broadcast_schedule_time(command):
    if "send_at" not in command:
        return None

    from werkzeug.exceptions import Forbidden
    from srv.web.app import settings
    from srv.web.schedule_picker import scheduled_time

    if settings().get("enable_scheduled_broadcasts", "1") != "1":
        raise Forbidden()
    value = command["send_at"]
    try:
        send_date, send_time = value.split("T") if isinstance(value, str) else ("", "")
        return scheduled_time({"send_date": send_date, "send_time": send_time})
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError("Choose a valid future date and time.") from exc


def schedule_template_broadcast(package, template_id, groups, when):
    from broadcasts import create_broadcast_record, fetch_template, template_broadcast_values
    from srv.web.app import db, ensure_message_vendor_schema
    from srv.web.scheduled_broadcasts import enqueue_plugin, ensure_schema

    ensure_message_vendor_schema()
    ensure_schema()
    with closing(db()) as connection:
        with connection.cursor() as cursor:
            template = fetch_template(cursor, template_id)
            if not template:
                raise RuntimeError("Message not found")
            record = create_broadcast_record(template_broadcast_values(template), groups=".".join(groups),
                                             sender=f"Plugin {package.name}"[:100])
            enqueue_plugin(cursor, package, record, when)
        connection.commit()
    return record["id"]


def dispatch_scheduled_broadcast(cursor, payload):
    from broadcasts import (
        create_broadcast_record, expand_broadcast_record_variables, expire_broadcasts_triggered_by_template,
        expire_message_rule_broadcasts, fetch_template, insert_prepared_broadcast,
    )
    from srv.web.app import ensure_message_vendor_schema

    plugin_id, digest = payload["_plugin"]
    package, state = load(plugin_id)
    if not package or package.digest != digest or "broadcast_manage" not in (active_grants(package, state) or ()):
        return False
    if not broadcast_groups_exist(payload["groups"].split(".")):
        return False

    ensure_message_vendor_schema()
    template_id = payload.get("template_id")
    if template_id and not fetch_template(cursor, template_id):
        return False
    record = create_broadcast_record(payload)
    if template_id:
        expand_broadcast_record_variables(cursor, record, source_values=payload)
    broadcast_id, expires_rule = insert_prepared_broadcast(cursor, record)
    if template_id and str(record.get("priority") or "").strip().lower() != "emergency":
        groups = record["groups"]
        expire_message_rule_broadcasts(cursor, expires_rule, [broadcast_id], trigger_groups=groups)
        expire_broadcasts_triggered_by_template(cursor, template_id, [broadcast_id], trigger_groups=groups)
    return True


def custom_broadcast(package, command, *, require_key):
    from broadcasts import create_broadcast_record, insert_prepared_broadcast, parse_vendor_specific, serialize_vendor_specific
    from srv.web.app import db, ensure_message_vendor_schema
    from srv.web.scheduled_broadcasts import enqueue_plugin, ensure_schema

    when = broadcast_schedule_time(command)
    groups = command.get("groups")
    if (not isinstance(groups, list) or not 1 <= len(groups) <= 20
            or not all(isinstance(group, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", group) for group in groups)):
        raise ValueError("Select valid recipient group IDs.")
    groups = list(dict.fromkeys(groups))
    if not broadcast_groups_exist(groups):
        raise ValueError("Select valid recipient group IDs.")
    title = command.get("title")
    short = command.get("shortmessage", title)
    long = command.get("longmessage", command.get("text", ""))
    if (not isinstance(title, str) or not 1 <= len(title.strip()) <= 100
            or not isinstance(short, str) or len(short) > 100
            or not isinstance(long, str) or len(long) > 4096):
        raise ValueError("Enter a valid broadcast title, short message, and long message.")
    priority = command.get("priority", "Normal")
    if priority not in ("Low", "Normal", "High", "Emergency"):
        raise ValueError("Choose a valid broadcast priority.")
    minutes = command.get("expires_minutes", 5)
    if type(minutes) is not int or not 1 <= minutes <= 1440:
        raise ValueError("Choose an expiration between 1 and 1440 minutes.")
    clips = {}
    media = broadcast_media(command, package=package, clips=clips)
    has_text = bool(short.strip() or long.strip() or media["image"])
    if not has_text and not media["audio"]:
        raise ValueError("Enter a message or add audio or an image.")
    message_type = ("Text+AudioMessage" if has_text else "AudioMessage") if media["audio"] else "TextMessage"
    color = command.get("color", "")
    if not isinstance(color, str) or (color and not re.fullmatch(r"#?[0-9a-fA-F]{6}", color)):
        raise ValueError("Enter a six-digit hex color.")
    vendor = command.get("vendor_specific", "")
    if not isinstance(vendor, str) or len(vendor.encode("utf-8")) > MAX_BROADCAST_VENDOR_BYTES:
        raise ValueError("Vendor Specific settings are too large.")
    vendor = serialize_vendor_specific(parse_vendor_specific(vendor))
    if len(vendor.encode("utf-8")) > MAX_BROADCAST_VENDOR_BYTES:
        raise ValueError("Vendor Specific settings are too large.")
    key = command.get("key")
    if (require_key and key is None) or (key is not None and (
        not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,100}", key)
    )):
        raise ValueError("Supply a valid broadcast deduplication key.")
    values = {"name": title, "shortmessage": short, "longmessage": long, "type": message_type,
              "priority": priority, "color": color.removeprefix("#"), "expires": f"{minutes}m",
              "vendor_specific": vendor, **media}
    if key is not None:
        values["id"] = hashlib.sha256(f"{package.storage_id}:{key}".encode()).hexdigest()[:32]
    record = create_broadcast_record(values, groups=".".join(groups), sender=f"Plugin {package.name}"[:100])
    ensure_message_vendor_schema()
    if when is not None:
        ensure_schema()
    with closing(db()) as connection:
        if clips:
            plugin_audio.store_clips(connection, package.storage_id, clips)
        with connection.cursor() as cursor:
            if key is not None:
                cursor.execute("INSERT IGNORE INTO ops_plugin_broadcast_receipts (broadcast_id) VALUES (%s)", (record["id"],))
                if not cursor.rowcount:
                    return {"id": record["id"], "already_sent": True}
            if when is not None:
                enqueue_plugin(cursor, package, record, when)
                broadcast_id = record["id"]
            else:
                broadcast_id, _ = insert_prepared_broadcast(cursor, record)
        connection.commit()
    return {"id": broadcast_id, "already_sent": False}


def run_scheduled_plugins():
    while True:
        try:
            packages, states, _ = catalog(enabled_only=True)
            for package in packages.values():
                grants = active_grants(package, states.get(package.key))
                if package.scheduled and grants is not None:
                    try:
                        result = run(package, grants, {"page": "", "method": "TICK", "fields": {}})
                        if isinstance(result.get("error"), str):
                            print_developer_log(
                                f"plugin {package.key} scheduled operation failed: {result['error'][:300]}", flush=True)
                    except Exception as exc:
                        print_developer_log(f"plugin {package.key} scheduled operation failed: {exc}", flush=True)
        except Exception as exc:
            print_developer_log(f"scheduled plugin scan failed: {exc}", flush=True)
        time.sleep(15)


if __name__ == "__main__":
    run_scheduled_plugins()
