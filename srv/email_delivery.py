"""SMTP transport and asynchronous broadcast mail delivery."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from email.errors import HeaderParseError
from email.headerregistry import Address
from email import policy
from email.message import EmailMessage
from email.utils import make_msgid
from html import escape
from pathlib import Path
import logging
import re
import smtplib
import ssl
import struct
import subprocess
from urllib.parse import parse_qs, unquote, urlsplit
import pymysql

from werkzeug.exceptions import HTTPException

from broadcasts import (
    filter_message_markdown, image_web_url, legacy_type, message_image_metadata, read_message_image,
    render_message_markdown,
)
from srv.notification_preferences import SETTINGS_PATH as NOTIFICATION_SETTINGS_PATH, broadcast_allowed

LOGGER = logging.getLogger(__name__)
MAIL_WORKER = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ops-mail")
AUDIO_PROMPT = "Please listen to the attached audio message."
EMAIL_THEME = """<meta name="color-scheme" content="light dark">
<meta name="supported-color-schemes" content="light dark">
<style>
  :root { color-scheme: light dark; supported-color-schemes: light dark; }
  @media (prefers-color-scheme: dark) {
    .logo-light { display: none !important; }
    .logo-dark { display: block !important; max-height: none !important; overflow: visible !important; }
    .broadcast-body { color: #eee !important; }
    .broadcast-footer { color: #bbb !important; }
  }
  [data-ogsc] .logo-light, [data-ogsb] .logo-light { display: none !important; }
  [data-ogsc] .logo-dark, [data-ogsb] .logo-dark {
    display: block !important; max-height: none !important; overflow: visible !important;
  }
</style>"""


def mailbox(value):
    try:
        address = Address(addr_spec=str(value or "").strip())
        if address.username and address.domain:
            return address.addr_spec
    except (ValueError, IndexError, HeaderParseError):
        pass
    return ""


def enabled(config):
    return config.get("email_transport") in {"postfix", "smtp"}


def broadcasts_allowed(config):
    return config.get("email_broadcasts", "1") == "1"


def broadcast_email_enabled(config):
    return enabled(config) and broadcasts_allowed(config)


def public_email_origin(value):
    origin = str(value or "").strip().rstrip("/")
    if "?" in origin or "#" in origin or not image_web_url(origin):
        return ""
    parsed = urlsplit(origin)
    return origin if parsed.scheme == "https" and not parsed.path else ""


def smtp_connection(config):
    host = config["email_host"]
    security = config.get("email_security", "starttls")
    port = int(config["email_port"])
    context = ssl.create_default_context()
    if security == "tls":
        return smtplib.SMTP_SSL(host, port, timeout=10, context=context)
    if security != "starttls":
        raise ValueError("Remote SMTP requires TLS.")
    smtp = smtplib.SMTP(host, port, timeout=10)
    try:
        smtp.starttls(context=context)
        return smtp
    except Exception:
        smtp.close()
        raise


def send_messages(config, messages):
    if config["email_transport"] == "postfix":
        for message in messages:
            subprocess.run(
                ["/usr/sbin/sendmail", "-i", "-t", "-f", config["email_from"]],
                input=message.as_bytes(policy=policy.SMTP),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=True,
            )
        return
    with smtp_connection(config) as smtp:
        if config.get("email_username"):
            smtp.login(config["email_username"], config.get("email_password", ""))
        for message in messages:
            try:
                smtp.send_message(message)
            except smtplib.SMTPRecipientsRefused:
                LOGGER.warning("SMTP rejected an OPS email recipient")


def _message_footer(config, product, broadcast):
    if broadcast is not None:
        sender = str(broadcast.get("sender") or "").strip() or "Unknown sender"
        sent_at = _format_event_time(broadcast.get("issued"))
        reason = f"Broadcast sent by {sender} at {sent_at}."
    else:
        organization = str(config.get("organization_name") or "").strip()
        account = f"{product} account" + (f" for {organization}" if organization else "")
        reason = f"You've received this message because it pertains to your {account}."
    disclaimer = "This email did not originate from the Open Paging Server Project."
    origin = public_email_origin(config.get("email_origin"))
    if origin:
        url = origin + NOTIFICATION_SETTINGS_PATH
        return (
            f"{reason} Notification Preferences: {url} {disclaimer}",
            f'{escape(reason)} <a href="{escape(url, quote=True)}">Notification Preferences</a> {disclaimer}',
        )
    return f"{reason} {disclaimer}", f"{escape(reason)} {disclaimer}"


def _format_event_time(value):
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(str(value))
        except ValueError:
            return "an unknown time and date"
    return value.astimezone().strftime("%B %d, %Y, %I:%M %p %Z")


def new_message(config, recipient, subject, plain, *, images=None, content=None, broadcast=None):
    product = str(config.get("product_name") or "").strip() or "Open Paging Server"
    plain_footer, html_footer = _message_footer(config, product, broadcast)
    message = EmailMessage()
    message["From"] = config["email_from"]
    message["To"] = recipient
    message["Subject"] = " ".join(str(subject).splitlines()).strip()
    message["Message-ID"] = make_msgid()
    message.set_content(f"{plain}\n\n{plain_footer}")

    def body(image):
        main = content(image) if content is not None else "".join(
            f'<p>{"<br>".join(escape(line) for line in paragraph.splitlines())}</p>'
            for paragraph in plain.split("\n\n") if paragraph
        )
        return f'{main}<p class="broadcast-footer" style="font-size:12px;color:#666">{html_footer}</p>'

    _add_branded_html(message, product, images or {}, body)
    return message


def broadcast_message(config, recipient, rendered, *, subject=None, audio=None, broadcast=None):
    product, short, plain_long, html_long, images = rendered
    plain = "\n\n".join(part for part in (short, plain_long) if part)

    def content(image):
        icon = image("icon", "", "width:32px;height:32px;object-fit:contain;vertical-align:middle;margin-right:10px")
        visual = image("image", "Broadcast image", "max-width:100%;height:auto")
        heading = f'<h2 style="font-size:20px">{icon}{escape(short)}</h2>' if icon or short else ""
        return f"{heading}{html_long}{visual}"

    message = new_message(config, recipient, subject or short or product, plain,
                          images=images, content=content, broadcast=broadcast or {})
    if audio is not None:
        filename, data = audio
        message.add_attachment(data, maintype="audio", subtype="wav", filename=filename)
    return message


def verification_message(config, recipient, username, url, *, registration=False):
    product = str(config.get("product_name") or "").strip() or "Open Paging Server"
    if registration:
        organization = str(config.get("organization_name") or "").strip() or product
        subject = f"Confirm your email to finish creating your {product} account"
        text = (f"To finish creating your account and start receiving announcements and emergency broadcasts from "
                f"{organization}, please verify your email. If you did not request this account, please contact a "
                "system administrator.")
    else:
        subject = f"Verify your email address on {product}"
        text = (f"Please verify the email address for your {product} account. "
                "If you did not request this, please contact a system administrator.")
    title = f"Welcome, {username}"
    expiry = "This link expires in 30 minutes."
    def content(_image):
        return (
            f'<h1 style="font-size:24px">{escape(title)}</h1><p>{escape(text)}</p>'
            f'<p><a href="{escape(url, quote=True)}" style="display:inline-block;padding:12px 20px;'
            'background-color:#ff8c00;color:#241400;font-weight:bold;text-decoration:none">'
            f'VERIFY MY EMAIL</a></p><p class="broadcast-footer" style="font-size:12px;color:#666">{expiry}</p>'
        )

    return new_message(
        config, recipient, subject, f"{title}\n\n{text}\n\nVERIFY MY EMAIL\n{url}\n\n{expiry}",
        images=_account_logos(config), content=content,
    )


def _account_logos(config):
    from srv.web.app import asset_path, truthy

    if not truthy(config.get("use_logo_in_sidebar", "1")):
        return {}
    return {
        f"logo-{mode}": broadcast_logo_asset(config, mode, asset_path, fetch_external=False)
        for mode in ("light", "dark")
    }


def account_security_message(config, recipient, username, event, occurred_at, source_ip, passkey_name=""):
    product = str(config.get("product_name") or "").strip() or "Open Paging Server"
    organization = str(config.get("organization_name") or "").strip()
    subject = f"Password changed on your {product} account"
    if organization:
        subject += f" for {organization}"
    title = f"Hi there, {username}"
    source = f"at {_format_event_time(occurred_at)} by {source_ip}"
    if event == "passkey_created":
        text = f'A passkey called “{passkey_name}” has been created for your account {username} {source}.'
    elif event == "passkey_deleted":
        text = f'The passkey “{passkey_name}” has been deleted for your account {username} {source}.'
    elif event == "password_changed":
        text = f"Your password has been changed for your account {username} {source}."
    else:
        raise ValueError(f"Unknown account security email event: {event}")
    text += " If you did not do this, contact your system administrator or help desk immediately."
    return new_message(
        config, recipient, subject, f"{title}\n\n{text}", images=_account_logos(config),
        content=lambda _image: f'<h1 style="font-size:24px">{escape(title)}</h1><p>{escape(text)}</p>',
    )


def _deliver_account_security(config, recipient, username, event, occurred_at, source_ip, passkey_name):
    try:
        message = account_security_message(config, recipient, username, event, occurred_at, source_ip, passkey_name)
        send_messages(config, [message])
    except Exception as exc:
        LOGGER.warning("Account security email delivery failed (%s)", type(exc).__name__)


def queue_account_security_email(user, event, *, passkey_name=""):
    from srv.web.app import client_ip, demo_mode_active, settings

    recipient = mailbox((user or {}).get("email"))
    if not recipient or demo_mode_active():
        return
    try:
        config = settings()
        if enabled(config) and mailbox(config.get("email_from")):
            MAIL_WORKER.submit(_deliver_account_security, config, recipient, user["username"], event,
                               datetime.now().astimezone(), client_ip(), passkey_name)
    except Exception as exc:
        LOGGER.warning("Could not queue account security email (%s)", type(exc).__name__)


def _add_branded_html(message, product, images, content):
    related = []

    def image(role, alt, style, *, logo=False):
        source = images.get(role)
        if not source:
            return ""
        cid = make_msgid()
        related.append((cid, role, source))
        size = ""
        if logo:
            metadata = message_image_metadata(source[0])
            width, height = metadata["width"], metadata["height"]
            scale = min(1, 230 / width, 100 / height)
            size = f' width="{max(1, round(width * scale))}" height="{max(1, round(height * scale))}"'
        return f'<img src="cid:{cid[1:-1]}" alt="{escape(alt)}"{size} style="{style}">'

    def logo(mode, background, foreground):
        return image(
            f"logo-{mode}", product,
            f"vertical-align:middle;color:{foreground};background-color:{background};"
            f"background-image:linear-gradient({background},{background})",
            logo=True,
        )

    light_logo = logo("light", "#fdfdfd", "#222222")
    dark_logo = logo("dark", "#202124", "#ffffff")
    if light_logo and dark_logo:
        branding = (
            f'<div class="logo-light">{light_logo}</div>'
            '<div class="logo-dark" style="display:none;max-height:0;overflow:hidden;mso-hide:all">'
            f'{dark_logo}</div>'
        )
    else:
        branding = light_logo or dark_logo or escape(product)
    message.add_alternative(
        f'<!doctype html><html><head>{EMAIL_THEME}</head><body>'
        '<div class="broadcast-body" style="max-width:640px;margin:auto;font-family:Arial,sans-serif;color:#222">'
        f'<div align="center" style="text-align:center;font-weight:bold">{branding}</div>'
        '<hr style="border:0;border-top:1px solid #ccc">'
        f'{content(image)}</div></body></html>',
        subtype="html",
    )
    html_part = message.get_payload()[-1]
    for cid, role, (data, mime) in related:
        maintype, subtype = mime.split("/", 1)
        extension = "jpg" if subtype == "jpeg" else subtype
        html_part.add_related(data, maintype=maintype, subtype=subtype, cid=cid,
                              disposition="inline", filename=f"broadcast-{role}.{extension}")
        html_part.get_payload()[-1]["X-Attachment-Id"] = cid[1:-1]
    if related:
        root_id = make_msgid()
        html_part.get_payload(0)["Content-ID"] = root_id
        html_part.set_param("type", "text/html")
        html_part.set_param("start", root_id)


def _asset_image(value, resolver):
    try:
        return read_message_image(value, resolver)
    except HTTPException:
        return None


def broadcast_logo_asset(config, mode, resolver, *, fetch_external=True):
    value = str(config.get(f"sidebar_logo_{mode}") or "").strip()
    bundled = Path(__file__).parent / "web" / "assets"
    fallback = f"OPENPAGINGSERVER-768x576-{mode.upper()}MODE.png"
    external = image_web_url(value)
    try:
        parsed = urlsplit(value)
    except ValueError:
        parsed = urlsplit("")
    origin = urlsplit(public_email_origin(config.get("email_origin")))
    if external and (parsed.scheme, parsed.netloc.lower()) != (origin.scheme, origin.netloc.lower()):
        source = _asset_image(external, resolver) if fetch_external else None
    else:
        path = unquote(parsed.path)
        if path.rstrip("/") in {"/assets", "/assets/index"}:
            name = parse_qs(parsed.query).get("raw", [""])[0]
        else:
            name = path.rsplit("/", 1)[-1]
        source = _asset_image(name, resolver)
        if source is None and path.startswith(("/assets/", "/bundled-assets/")):
            source = _asset_image(name, lambda filename: bundled / filename)
    return source or _asset_image(fallback, lambda filename: bundled / filename)


def _broadcast_wav(frames, metadata, *, pcm):
    channels = metadata["audio_channels"]
    rate = metadata["audio_sample_rate"]
    width = metadata["audio_sample_width"]
    block_size = channels * width
    samples = b"".join(frames)
    if not samples:
        raise ValueError("Broadcast has no playable audio")

    fmt = struct.pack("<HHIIHH", 1 if pcm else 7, channels, rate, rate * block_size, block_size, width * 8)
    fact = b""
    if not pcm:
        fmt += b"\x00\x00"
        fact = struct.pack("<4sII", b"fact", 4, len(samples) // block_size)
    header = b"WAVE" + struct.pack("<4sI", b"fmt ", len(fmt)) + fmt + fact
    header += struct.pack("<4sI", b"data", len(samples))
    padding = b"\x00" if len(samples) % 2 else b""
    return b"".join((struct.pack("<4sI", b"RIFF", len(header) + len(samples) + len(padding)),
                     header, samples, padding))


def _broadcast_audio(record, codec, title):
    from endpoints import broadcast_audio_frames, internal_stream_audio_metadata, internal_streaming_uses_pcm

    issued = record.get("issued")
    try:
        timestamp = datetime.fromisoformat(str(issued))
    except ValueError:
        timestamp = datetime.now()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).strip(" .") or "broadcast"
    filename = f"{name}-{timestamp:%Y-%m-%d_%H-%M-%S}.wav"
    metadata = internal_stream_audio_metadata(codec)
    codec = metadata["internal_streaming_codec"]
    frames = broadcast_audio_frames(record.get("audio") or "", codec)
    data = _broadcast_wav(frames, metadata, pcm=internal_streaming_uses_pcm(codec))
    return filename, data


def _deliver_broadcast(config, record, user_ids, all_users, excluded_ids, codec):
    from srv.web.app import asset_path, ensure_identity_access_schema, query_all, truthy, user_account_is_expired

    try:
        ensure_identity_access_schema()
        sql = """
            SELECT id, email, accountexpire, ldap_account_disabled
            FROM users WHERE email IS NOT NULL AND email <> '' AND email_verified<>0
        """
        if user_ids and not all_users:
            sql += " AND id IN (" + ", ".join(["%s"] * len(user_ids)) + ")"
        recipients = {}
        params = () if all_users else user_ids
        try:
            rows = query_all(sql.replace("SELECT id, email,", "SELECT id, email, notification_preferences,"), params)
        except pymysql.err.OperationalError as exc:
            if exc.args[0] != 1054:
                raise
            rows = query_all(sql, params)
        for row in rows:
            address = mailbox(row["email"])
            if (address and str(row["id"]) not in excluded_ids and not user_account_is_expired(row)
                    and broadcast_allowed(row.get("notification_preferences"), record.get("priority"), "email")):
                recipients.setdefault(address.casefold(), address)
        if not recipients:
            return

        product = config.get("product_name", "").strip() or "Open Paging Server"
        use_logo = truthy(config.get("use_logo_in_sidebar", "1"))
        kind = legacy_type(record.get("type"))
        short = record.get("shortmessage") or ""
        title = str(record.get("name") or "").strip() or short or "Broadcast"
        icon = str(record.get("icon") or "").strip()
        visual = str(record.get("image") or "").strip()
        images = {
            "logo-light": broadcast_logo_asset(config, "light", asset_path) if use_logo else None,
            "logo-dark": broadcast_logo_asset(config, "dark", asset_path) if use_logo else None,
            "icon": _asset_image(icon, asset_path) if kind != "audio" else None,
            "image": _asset_image(visual, asset_path),
        }
        long = record.get("longmessage") or ""
        if kind == "audio":
            rendered = (product, "", AUDIO_PROMPT, f"<p>{AUDIO_PROMPT}</p>", images)
        else:
            rendered = (product, short, filter_message_markdown(long), render_message_markdown(long), images)
        audio = _broadcast_audio(record, codec, title) if kind in {"audio", "text+audio"} else None
        subject = short or (title if kind == "audio" else product)
        send_messages(config, (broadcast_message(config, address, rendered, subject=subject, audio=audio, broadcast=record)
                               for address in recipients.values()))
    except Exception as exc:
        LOGGER.warning("Broadcast %s email delivery failed (%s)", record.get("id"), type(exc).__name__)


def queue_broadcast_email(record, targets, codec=None):
    if legacy_type(record.get("type")) not in {"text", "audio", "text+audio"}:
        return False
    groups = {part.strip() for part in str(record.get("groups") or "").split(".")}
    all_users = not record.get("explicit_targets") and "0" in groups
    user_ids = tuple(token[5:] for token in targets if token.startswith("user/") and token[5:].isascii() and token[5:].isdigit())
    if not all_users and not user_ids:
        return False
    excluded = record.get("exclude_targets") or []
    if isinstance(excluded, str):
        excluded = excluded.replace(",", " ").split()
    excluded_ids = {token[5:] for token in excluded if token.startswith("user/")}

    from srv.web.app import demo_mode_active, settings
    if demo_mode_active():
        return False
    config = settings()
    if not broadcast_email_enabled(config):
        return False
    if codec is None:
        codec = config.get("internal_streaming_codec")
    MAIL_WORKER.submit(_deliver_broadcast, config, record.copy(), user_ids, all_users, excluded_ids, codec)
    return True
