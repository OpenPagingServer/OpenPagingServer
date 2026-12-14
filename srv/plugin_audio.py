from contextlib import closing
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import tempfile


CLIP_PREFIX = "plugin-clip/"
REFERENCE_PREFIX = "plugin-audio/"
MAX_CLIP_BYTES = 512 * 1024
REFERENCE = re.compile(r"plugin-audio/([0-9a-f]{64})/([a-z][a-z0-9_-]{0,47})\.mp3")


@dataclass(frozen=True)
class AudioClip:
    label: str
    icon: str
    data: bytes


def clip_reference(owner, name, clip):
    digest = hashlib.sha256(f"{owner}\0{name}\0{clip.label}\0".encode() + clip.data).hexdigest()
    return f"{REFERENCE_PREFIX}{digest}/{name}.mp3"


def is_reference(value):
    return isinstance(value, str) and value.startswith(REFERENCE_PREFIX)


def store_clips(connection, owner, clips):
    with connection.cursor() as cursor:
        for reference, clip in clips.items():
            digest, name = REFERENCE.fullmatch(reference).groups()
            cursor.execute(
                """INSERT IGNORE INTO ops_plugin_audio (digest, owner_id, clip_id, label, contents)
                   VALUES (%s,%s,%s,%s,%s)""",
                (digest, owner, name, clip.label, clip.data),
            )
    connection.commit()


def resolve_clip(value):
    if not isinstance(value, str) or not (match := REFERENCE.fullmatch(value)):
        return None
    from active_broadcast_store import RUNTIME_DIR
    from endpoints import get_dict_db_connection

    digest, name = match.groups()
    folder = RUNTIME_DIR / "plugin-audio"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink():
        return None
    target = folder / f"{digest}-{name}.mp3"
    if target.is_file() and not target.is_symlink():
        return target
    with closing(get_dict_db_connection()) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT contents FROM ops_plugin_audio WHERE digest=%s AND clip_id=%s", (digest, name))
        row = cursor.fetchone()
    if not row:
        return None
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as file:
            temporary = Path(file.name)
            file.write(row["contents"])
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target
