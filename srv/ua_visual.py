import io
import re
import secrets
import time
from pathlib import Path


DIRECTORY = Path("/run/openpagingserver/visual")
TOKEN = re.compile(r"[a-f0-9]{32}")
MIME_TYPES = {"page.xml": "application/xml", "image.png": "image/png"}
LIFETIME = 300


def ua_visual_instruct(modules, user_agent):
    for module in modules:
        lookup = getattr(module, "ua_visual_instruct", None)
        if callable(lookup):
            result = lookup(str(user_agent or "")[:512])
            if result:
                return result
    return None


def simple_text(short, long):
    short, long = (str(value or "").strip() for value in (short, long))
    if short and " ".join(short.split()).casefold() not in " ".join(long.split()).casefold():
        return " ".join(part for part in (short, long) if part)
    return long


def callback_content(token, filename):
    if not TOKEN.fullmatch(token) or filename not in MIME_TYPES:
        return None
    path = DIRECTORY / f"{token}-{filename}"
    try:
        if time.time() - path.stat().st_mtime <= LIFETIME:
            return path.read_bytes(), MIME_TYPES[filename]
    except FileNotFoundError:
        pass
    return None


def popup(instruction, base, title, body, image):
    DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    now = time.time()
    for entry in DIRECTORY.iterdir():
        if entry.name.endswith(("-page.xml", "-image.png")):
            try:
                if now - entry.stat().st_mtime > LIFETIME:
                    entry.unlink(missing_ok=True)
            except FileNotFoundError:
                pass
    token = secrets.token_hex(16)
    url = f"{base}/phoneprov/visual/{token}"
    image_url = ""
    if image and instruction.get("image"):
        from PIL import Image

        width, height, mode = instruction["image"]
        try:
            with Image.open(image) as source:
                if source.width * source.height <= 16_000_000:
                    picture = source.convert(mode)
                    picture.thumbnail((width, height), Image.Resampling.LANCZOS)
                    canvas = Image.new(mode, (width, height), "white")
                    canvas.paste(picture, ((width - picture.width) // 2, (height - picture.height) // 2))
                    encoded = io.BytesIO()
                    canvas.save(encoded, format="PNG")
                    (DIRECTORY / f"{token}-image.png").write_bytes(encoded.getvalue())
                    image_url = url + "/image.png"
        except (OSError, ValueError, Image.DecompressionBombError):
            pass
    page = instruction["document"](title, body, image_url)
    (DIRECTORY / f"{token}-page.xml").write_bytes(page.encode("utf-8") if isinstance(page, str) else page)
    return instruction["execute"](url + "/page.xml")
