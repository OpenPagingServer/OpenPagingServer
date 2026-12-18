from colorsys import rgb_to_hsv
from io import BytesIO
import json
import re
import wave
from subprocess import TimeoutExpired
from tempfile import SpooledTemporaryFile
from html import escape
from urllib.parse import urlencode

from flask import Response, abort, jsonify, request, send_file

from active_broadcast_store import broadcast_widget_visibility, fetch_active_broadcast
from broadcasts import image_web_url, read_message_image, render_message_markdown
from srv.web import font_support
from clientd import first_audio_name
from srv.web_widget import (
    ALERTS, DEFAULT_ACCENT, ENDPOINTS, HEX_COLOR, LIVE_ALERT_SECONDS,
    RECORDING_ID, RECORDINGS_FOLDER, WIDGET_ICONS,
    config, ensure_schema, normalize_origin,
)


ASSETS = {
    "web-widget.js": "web-widget.js",
    "web-widget-frame.js": "web-widget-frame.js",
    "web-widget.css": "web-widget.css",
    "material-buttons.css": "material-buttons.css",
    "roboto/Roboto.ttf": "roboto/Roboto.ttf",
    "fontawesome/css/all.min.css": "fontawesome/css/all.min.css",
    "fontawesome/webfonts/fa-solid-900.woff2": "fontawesome/webfonts/fa-solid-900.woff2",
    "fontawesome/webfonts/fa-regular-400.woff2": "fontawesome/webfonts/fa-regular-400.woff2",
    "fontawesome/webfonts/fa-brands-400.woff2": "fontawesome/webfonts/fa-brands-400.woff2",
}
ASSET_URL = "/api/web-widget-assets"
ICON_CLASS = re.compile(r"(?:(fa-solid|fa-regular|fa-brands|fas|far|fab) )?(fa-[a-z0-9-]+)")
AUDIO_MIMES = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".opus": "audio/ogg",
               ".m4a": "audio/mp4", ".aac": "audio/aac", ".flac": "audio/flac"}


def fallback_icon(alert):
    source = alert.get("source_module", "").lower()
    kind = alert.get("type", "").lower()
    if source == "bell" or "bell" in kind:
        return "fa-bell"
    if "multicast" in source or "multicast" in kind:
        return "fa-tower-broadcast"
    if "line-in" in kind or source == "soundcard":
        return "fa-volume-high"
    if source == "servicemonitor":
        return "fa-heart-pulse"
    if source == "httprequest":
        return "fa-link"
    if source == "webwidget":
        return "fa-window-maximize"
    if source == "siptrunks" or "page" in kind:
        return "fa-microphone"
    if "audio" in kind:
        return "fa-headphones"
    if "image" in kind:
        return "fa-image"
    return "fa-message"


def relative_luminance(rgb):
    channels = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in rgb]
    return sum(value * weight for value, weight in zip(channels, (0.2126, 0.7152, 0.0722)))


def accent_colors(accent):
    rgb = tuple(int(accent[index:index + 2], 16) / 255 for index in (1, 3, 5))
    hue, saturation, _ = rgb_to_hsv(*rgb)
    warm = hue <= 44 / 360 and saturation >= 0.4
    if warm:
        while relative_luminance(rgb) > 1.05 / 4.5 - 0.05:
            rgb = tuple(value * 0.99 for value in rgb)
        return "#" + "".join(f"{int(value * 255):02x}" for value in rgb), "#ffffff"
    return accent, "#000000" if relative_luminance(rgb) > 0.179 else "#ffffff"


def history_seconds(options):
    return options["expired_hours"] * 3600


def publishable_name(value):
    return bool(value and not value.startswith(".") and not re.search(r"[/\\:\x00]", value))


def register_widget_routes(app, *, db, query_one, query_all, assets, asset_path, runtime_dir):
    def endpoint(token):
        if not re.fullmatch(r"[a-f0-9]{32}", token):
            abort(404)
        try:
            site = normalize_origin(request.args.get("site", ""))
        except ValueError:
            abort(403)
        ensure_schema(db)
        row = query_one(f"SELECT * FROM {ENDPOINTS} WHERE token=%s", (token,))
        if not row:
            abort(404)
        options = config(row)
        if options["origins"] and site not in options["origins"]:
            abort(403)
        return row, options, site

    def private_response(response):
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        return response

    @app.get(f"{ASSET_URL}/<path:filename>")
    def web_widget_asset(filename):
        if filename not in ASSETS:
            abort(404)
        max_age = 0 if filename.startswith("web-widget") else 3600
        return send_file(assets / ASSETS[filename], max_age=max_age)

    @app.get("/api/web-widget/<token>/custom.css")
    def web_widget_custom_css(token):
        _, options, _site = endpoint(token)
        return private_response(Response(options["custom_css"], mimetype="text/css"))

    @app.get("/api/web-widget/<token>")
    def web_widget_frame(token):
        _, options, site = endpoint(token)
        theme = options["theme"]
        accent = options["accent"] if HEX_COLOR.fullmatch(options["accent"]) else DEFAULT_ACCENT
        accent, foreground = accent_colors(accent)
        hover_tint = "#000000" if foreground == "#ffffff" else "#ffffff"
        button_icon = WIDGET_ICONS.get(options["widget_icon"], WIDGET_ICONS["warning"])
        title = escape(options["title"])
        site_query = urlencode({"site": site})
        feed_url = escape(f"/api/web-widget/{token}/feed?{site_query}", quote=True)
        custom_styles = ""
        if options["custom_css"].strip():
            css_url = escape(f"/api/web-widget/{token}/custom.css?{site_query}", quote=True)
            custom_styles = f'<link rel="stylesheet" href="{css_url}">'
        body = f"""<!doctype html>
<html lang="en" data-theme="{theme}">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title><link rel="stylesheet" href="{ASSET_URL}/web-widget.css">
<link rel="stylesheet" href="{ASSET_URL}/material-buttons.css">
<link rel="stylesheet" href="{ASSET_URL}/fontawesome/css/all.min.css">{custom_styles}
<script defer src="{ASSET_URL}/web-widget-frame.js"></script>
</head>
<body style="--widget-accent:{accent};--widget-on-accent:{foreground};--widget-hover-tint:{hover_tint}" data-site="{escape(site, quote=True)}" data-feed="{feed_url}"
data-position="{options['position']}" data-banner-seconds="{options['banner_seconds']}" data-recent-seconds="{LIVE_ALERT_SECONDS}"
data-fullscreen-emergencies="{str(options['fullscreen_emergencies']).lower()}">
<main class="widget">
<section id="banner" class="banner" aria-live="polite" hidden>
<div id="banner-content"></div>
<button type="button" id="dismiss" class="icon-button" aria-label="Dismiss alert"><i class="fa-solid fa-xmark" aria-hidden="true"></i></button>
</section>
<section id="panel" class="panel" aria-labelledby="panel-title" hidden>
<header><h1 id="panel-title">{title}</h1>
<button type="button" id="close" class="icon-button" aria-label="Close alerts"><i class="fa-solid fa-xmark" aria-hidden="true"></i></button></header>
<div class="history"><ol id="alerts"></ol></div>
</section>
<button type="button" id="toggle" class="toggle" aria-expanded="false" aria-controls="panel" hidden>
<i class="fa-solid {button_icon}" aria-hidden="true"></i><span>{title}</span><span id="count" class="count" hidden></span></button>
</main>
<dialog id="emergency" aria-labelledby="emergency-label emergency-title">
<div class="emergency-scroll">
<div class="emergency-label" id="emergency-label"><i class="fa-solid fa-triangle-exclamation" aria-hidden="true"></i> Emergency alert</div>
<div id="emergency-content"></div>
</div>
<div class="emergency-actions"><button type="button" class="filled-button" id="emergency-dismiss" autofocus>Dismiss</button></div>
</dialog>
</body></html>"""
        response = Response(body, mimetype="text/html")
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            f"frame-ancestors {site}; default-src 'none'; script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; font-src 'self'; connect-src 'self'; "
            "img-src 'self'; media-src 'self'; base-uri 'none'; form-action 'none'"
        )
        return response

    def audio_source(row, alert):
        event_id = row["event_id"]
        if alert.get("live"):
            from livepaged import live_recording_path

            columns = query_all("SHOW COLUMNS FROM broadcasts LIKE 'page_recording'")
            history = query_one(
                "SELECT delivery, page_recording FROM broadcasts WHERE id=%s", (event_id,),
            ) if columns else None
            path = live_recording_path(history.get("page_recording")) if history else None
            if path:
                return path, "audio/wav", False
            record = fetch_active_broadcast(event_id)
            pending = any((item or {}).get("delivery") == "live" for item in (record, history))
            return None, "", pending

        if alert.get("recorded") and RECORDING_ID.fullmatch(event_id):
            archive = (runtime_dir / RECORDINGS_FOLDER).resolve()
            archived = (archive / f"{event_id}.wav").resolve()
            if archived.parent == archive and archived.is_file():
                return archived, "audio/wav", False
            record = fetch_active_broadcast(event_id)
            delivery = str((record or {}).get("delivery") or "")
            if record and (delivery in {"", "pending"} or delivery.startswith("sending:")):
                return None, "", True
            root = (runtime_dir / "broadcast-recordings").resolve()
            path = (root / f"broadcast-{event_id}.wav").resolve()
            if path.parent == root and path.is_file() and path.stat().st_size > 44:
                if not record or record.get("runtime_recording"):
                    return path, "audio/wav", False

        name = first_audio_name(alert)
        if name:
            from srv.plugin_audio import is_reference, resolve_clip

            if is_reference(name):
                return resolve_clip(name), "audio/mpeg", False
            if publishable_name(name):
                path = asset_path(name)
                if path.is_file() and path.suffix.lower() in AUDIO_MIMES:
                    return path, AUDIO_MIMES[path.suffix.lower()], False
        return None, "", False

    @app.get("/api/web-widget/<token>/feed")
    def web_widget_feed(token):
        row, options, site = endpoint(token)
        visible = broadcast_widget_visibility(history_seconds(options))
        event_ids = list(visible)
        rows = []
        for start in range(0, len(event_ids), 500):
            batch = event_ids[start:start + 500]
            placeholders = ",".join(["%s"] * len(batch))
            rows.extend(query_all(
                f"SELECT id, event_id, payload, UNIX_TIMESTAMP(created_at) AS received FROM {ALERTS} "
                f"WHERE endpoint_id=%s AND event_id IN ({placeholders})",
                (row["id"], *batch),
            ))
        rows.sort(key=lambda item: (visible[item["event_id"]] is None, item["received"], item["id"]), reverse=True)
        result = []
        font_catalog = None
        for item in rows:
            alert = json.loads(item["payload"])
            icon = alert.get("icon", "").strip()
            icon_class = ICON_CLASS.fullmatch(icon)
            media = f"/api/web-widget/{token}/media/{item['id']}"
            site_query = urlencode({"site": site})
            audio_candidate = alert.get("audio") or alert.get("recorded") or alert.get("live")
            font = alert.get("font", "")
            font_info = None
            if font in font_support.GENERIC_FONTS:
                font_info = {"family": font, "generic": font in font_support.CSS_GENERIC_FONTS}
            elif font:
                if font_catalog is None:
                    font_catalog = font_support.system_fonts()
                if record := font_catalog.get(font):
                    font_info = {"id": record["id"], "url": f"{media}/font?{site_query}"}
            result.append({
                "id": str(item["id"]),
                "received": float(item["received"]),
                "active": visible[item["event_id"]] is None,
                "title": alert["shortmessage"] or alert["name"] or alert["type"],
                "message_html": render_message_markdown(alert["longmessage"], allow_images=False),
                "font": font_info,
                "color": alert.get("color", ""),
                "priority": alert["priority"],
                "sender": alert["sender"],
                "fallback_icon": fallback_icon(alert),
                "icon_class": " ".join((icon_class[1] or "fa-solid", icon_class[2])) if icon_class else "",
                "icon": f"{media}/icon?{site_query}" if publishable_name(icon) and not icon_class else "",
                "image": f"{media}/image?{site_query}" if options["show_images"] and alert["image"] else "",
                "audio": f"{media}/audio?{site_query}" if options["include_audio"] and audio_candidate else "",
            })
        return private_response(jsonify(alerts=result))

    @app.get("/api/web-widget/<token>/media/<int:alert_id>/<kind>")
    def web_widget_media(token, alert_id, kind):
        row, options, _site = endpoint(token)
        if kind not in {"icon", "image", "audio", "font"} or not 0 < alert_id < 2**64:
            abort(404)
        item = query_one(
            f"SELECT event_id, payload FROM {ALERTS} WHERE endpoint_id=%s AND id=%s",
            (row["id"], alert_id),
        )
        if not item or item["event_id"] not in broadcast_widget_visibility(history_seconds(options), item["event_id"]):
            abort(404)
        alert = json.loads(item["payload"])
        if kind == "font":
            font = alert.get("font", "")
            record = font_support.system_fonts().get(font) if font and font not in font_support.GENERIC_FONTS else None
            if not record:
                abort(404)
            try:
                data = font_support.sanitize_stored_font(record["path"], record["id"])
            except (OSError, ValueError, RuntimeError, TimeoutExpired):
                abort(404)
            mimetype = "font/otf" if data.startswith(b"OTTO") else "font/ttf"
            return private_response(send_file(BytesIO(data), mimetype=mimetype, conditional=True))
        if kind == "audio":
            if not options["include_audio"]:
                abort(404)
            if alert.get("public_audio"):
                from endpoints import ENDPOINT_PCM_CHANNELS, ENDPOINT_PCM_SAMPLE_RATE, endpoint_pcm_audio_frames
                def resolve_public_asset(name):
                    if publishable_name(name):
                        path = asset_path(name)
                        if path.is_file() and path.suffix.lower() in AUDIO_MIMES:
                            return path
                    return None

                data = SpooledTemporaryFile(max_size=1024 * 1024)
                try:
                    with wave.open(data, "wb") as audio:
                        audio.setnchannels(ENDPOINT_PCM_CHANNELS)
                        audio.setsampwidth(2)
                        audio.setframerate(ENDPOINT_PCM_SAMPLE_RATE)
                        for frame in endpoint_pcm_audio_frames(alert.get("audio"), resolve_file=resolve_public_asset):
                            audio.writeframesraw(frame)
                    length = data.tell()
                    if length <= 44:
                        abort(404)
                    data.seek(0)
                    response = send_file(data, mimetype="audio/wav", conditional=False)
                    response.content_length = length
                except Exception:
                    data.close()
                    raise
                return private_response(response)
            path, mime, pending = audio_source(item, alert)
            if pending:
                return private_response(Response(status=202, headers={"Retry-After": "3"}))
            if not path:
                abort(404)
            return private_response(send_file(path, mimetype=mime, conditional=True))
        if kind == "image" and not options["show_images"]:
            abort(404)
        value = alert[kind]
        if not (publishable_name(value) or (kind == "image" and image_web_url(value))):
            abort(404)
        image = read_message_image(value, asset_path)
        if not image:
            abort(404)
        data, mime = image
        return private_response(Response(data, mimetype=mime))

