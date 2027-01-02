import hmac
import json
import re
import secrets
import ssl
import tarfile
from contextlib import contextmanager
from http.client import HTTPException, HTTPSConnection
from tempfile import SpooledTemporaryFile
from threading import Lock
from time import monotonic
from urllib.parse import urlencode, urlsplit
from xml.etree.ElementTree import ParseError

from flask import Response, abort, current_app, g, jsonify, request, session, stream_with_context
from werkzeug.datastructures import FileStorage

import endpoints
from srv import plugins
from srv.web.app import demo_mode_enabled, h, legacy_page, legacy_user_context, query_one, require_admin
from srv.web.package_upload import (
    MAX_MODULE_UPLOAD_BYTES, minimum_ops_version_message, package_version_key, save_uploaded_endpoint_module,
)

MARKETPLACE = "/admin/marketplace"
PACKAGE_TYPES = {"opsplugin": "Plugin", "opsepm": "Endpoint module"}
CATEGORIES = {"": "All", "opsplugin": "Plugins", "opsepm": "Endpoint modules"}
SORTS = {"newest": "Newest first", "popular": "Most downloaded", "name": "Name A–Z"}
RANKINGS = ("Top rated", "Top downloaded", "Top trending")
ARTWORK_TYPES = {"image/png", "image/jpeg", "image/webp"}
ARTWORK_LIMIT = 2 * 1024 * 1024
METADATA_LIMIT = 8 * 1024 * 1024
OFFLINE_MESSAGE = "The Marketplace is offline."
UPDATE_CACHE_SECONDS = 300
update_cache = {}
update_cache_lock = Lock()
install_lock = Lock()


class MarketplaceError(Exception):
    def __init__(self, message, status=503):
        super().__init__(message)
        self.status = status


def marketplace_host():
    row = query_one("SELECT value FROM systemsettings WHERE parameter=%s", ("marketplace_server",))
    origin = str(row["value"] or "") if row else ""
    match = re.fullmatch(r"https://([a-zA-Z0-9.-]+)(?::443)?/?", origin.strip())
    if not match:
        raise MarketplaceError("Set the Marketplace server to an HTTPS origin on port 443.")
    return match[1]


@contextmanager
def upstream(host, page, **parameters):
    connection = HTTPSConnection(host, port=443, timeout=12, context=ssl.create_default_context())
    try:
        path = "/index.php?" + urlencode({"page": page, **parameters})
        connection.request("GET", path, headers={"Accept-Encoding": "identity"})
        response = connection.getresponse()
        if response.status == 404:
            raise MarketplaceError("The Marketplace item is unavailable.", 404)
        if response.status == 409:
            raise MarketplaceError("The package version changed. Reload the listing and try again.", 409)
        if response.status >= 500:
            raise MarketplaceError(OFFLINE_MESSAGE)
        if response.status != 200:
            raise MarketplaceError("The Marketplace returned an unexpected response.")
        yield response
    except ssl.SSLCertVerificationError as exc:
        raise MarketplaceError("The Marketplace TLS certificate could not be verified by this server.") from exc
    except (OSError, HTTPException) as exc:
        raise MarketplaceError(OFFLINE_MESSAGE) from exc
    finally:
        connection.close()


def response_chunks(response, limit):
    deadline = monotonic() + 90
    total = 0
    while chunk := response.read1(64 * 1024):
        total += len(chunk)
        if total > limit:
            raise MarketplaceError("The Marketplace response exceeds the allowed size.")
        if monotonic() > deadline:
            raise MarketplaceError(OFFLINE_MESSAGE)
        yield chunk
    if response.length not in (None, 0):
        raise MarketplaceError("The Marketplace transfer ended before it was complete.")


def marketplace_data(host, page, **parameters):
    with upstream(host, page, format="ops-v1", **parameters) as response:
        if response.headers.get_content_type() != "application/json":
            raise MarketplaceError("The Marketplace API is unavailable.")
        try:
            data = json.loads(b"".join(response_chunks(response, METADATA_LIMIT)))
        except (ValueError, RecursionError) as exc:
            raise MarketplaceError("The Marketplace returned invalid data.") from exc
        if not isinstance(data, dict):
            raise MarketplaceError("The Marketplace returned invalid data.")
        return data


def listing_url(**parameters):
    return MARKETPLACE + ("?" + urlencode(parameters) if parameters else "")


def installed_packages():
    if "marketplace_installed" not in g:
        plugin_packages, _, _ = plugins.catalog()
        packages = {("opsplugin", key): package.version for key, package in plugin_packages.items()
                    if not key.startswith("dev:")}
        packages.update({
            ("opsepm", key): package["manifest"].get("version") or ""
            for key, package in endpoints.discover_endpoint_packages(extract_if_trusted=False).items()
            if package.get("trusted")
        })
        g.marketplace_installed = packages
    return g.marketplace_installed


def installed_version(kind, release):
    key = release.get("manifest_id")
    return installed_packages().get((kind, key)) if isinstance(key, str) and key else None


def update_available(installed, release):
    if not installed:
        return False
    version = release.get("manifest_version") or release["version"]
    try:
        return package_version_key(version) > package_version_key(installed)
    except ValueError:
        return False


def available_updates(host):
    installed = installed_packages()
    if not installed:
        return []
    with update_cache_lock:
        cached = update_cache.get(host)
        if cached is None or monotonic() >= cached[0]:
            try:
                releases = marketplace_data(host, "updates")["packages"]
                cached = (monotonic() + UPDATE_CACHE_SECONDS, releases)
            except MarketplaceError as exc:
                cached = (monotonic() + 20, (str(exc), exc.status))
            update_cache[host] = cached
    if isinstance(cached[1], tuple):
        raise MarketplaceError(*cached[1])
    updates = []
    for release in cached[1]:
        current = installed.get((release["package_type"], release["manifest_id"]))
        if (update_available(current, release)
                and (release["package_type"] != "opsplugin"
                     or not minimum_ops_version_message(release.get("minimum_ops_version")))):
            updates.append({**release, "installed_version": current})
    return updates


def update_summary(host):
    updates = available_updates(host)
    modules = {item["manifest_id"]: int(item["id"]) for item in updates if item["package_type"] == "opsepm"}
    return {"plugins": sum(item["package_type"] == "opsplugin" for item in updates), "modules": modules}


def updates_page(host):
    cards = ""
    for release in available_updates(host):
        kind = release["package_type"]
        listing = listing_url(id=release["id"])
        notes = h(release.get("release_notes") or "No release notes.")
        cards += f"""
        <article class="market-panel">
            <h2><a href="{h(listing)}">{h(release["name"])}</a></h2>
            <p class="market-meta">{h(PACKAGE_TYPES[kind])} · {h(release["installed_version"])} → {h(release["version"])}</p>
            <p class="market-notes">{notes}</p>
            {release_action(release["id"], kind, release, label="Update")}
        </article>"""
    return f"""
    <a class="market-back" href="{MARKETPLACE}"><i class="fa-solid fa-arrow-left" aria-hidden="true"></i> Marketplace</a>
    <h1>Updates</h1>
    {transfer_status()}
    {cards or '<p>No updates available.</p>'}"""


def transfer_status():
    return """
    <div class="market-transfer" hidden>
        <p role="status"></p>
        <progress aria-label="Download progress"></progress>
    </div>"""


def artwork(kind, item_id, alt="", style=""):
    src = MARKETPLACE + "/media?" + urlencode({"kind": kind, "id": item_id})
    return f'<img class="{h(style)}" src="{h(src)}" alt="{h(alt)}">'


def media_response(host):
    kind = request.args.get("kind")
    item_id = request.args.get("id", type=int)
    if kind not in {"slide", "cover", "icon", "screenshot"} or not item_id or item_id < 1:
        abort(404)
    with upstream(host, "media", kind=kind, id=item_id) as response:
        mime = response.headers.get_content_type()
        if mime not in ARTWORK_TYPES:
            raise MarketplaceError("Unsupported Marketplace artwork.", 404)
        image = b"".join(response_chunks(response, ARTWORK_LIMIT))
    return Response(image, mimetype=mime, headers={"Cache-Control": "private, no-store",
                                                    "X-Content-Type-Options": "nosniff"})


def banner_link(value):
    try:
        url = urlsplit(value)
        if url.scheme == "https" and url.hostname and url.port in (None, 443) and url.username is None:
            return url.geturl()
    except ValueError:
        pass
    return ""


def slideshow(slides):
    if not slides:
        return '<div class="market-hero"><h1>Welcome</h1></div>'
    banners = []
    for index, slide in enumerate(slides):
        image = artwork("slide", slide["id"], slide["alt_text"])
        link = banner_link(slide.get("link_url") or "")
        if link:
            image = f'<a href="{h(link)}" target="_blank" rel="noopener noreferrer">{image}</a>'
        banners.append(f'<div data-market-slide{"" if index == 0 else " hidden"}>{image}</div>')
    controls = ""
    if len(banners) > 1:
        controls = """
        <div class="market-slide-controls" hidden>
            <button type="button" data-market-step="-1" aria-label="Previous slide">‹</button>
            <span data-market-position></span>
            <button type="button" data-market-step="1" aria-label="Next slide">›</button>
            <button type="button" data-market-toggle>Pause</button>
        </div>"""
    return f'<div class="market-hero" data-market-slideshow aria-label="Marketplace slideshow">{"".join(banners)}{controls}</div>'


def metrics(item):
    count = int(item.get("review_count") or 0)
    rating = ""
    if count:
        average = float(item["average_rating"])
        rating = f'<span><i class="fa-solid fa-star" aria-hidden="true"></i> {average:.1f} <small>({count:,})</small></span>'
    downloads = int(item["downloads"])
    return f'<div class="market-metrics"><span><i class="fa-solid fa-download" aria-hidden="true"></i> {downloads:,}</span>{rating}</div>'


def package_card(item):
    item_id = item["id"]
    name = item["name"]
    cover = artwork("cover", item_id, style="market-cover") if int(item["has_cover"]) else ""
    icon = artwork("icon", item_id, style="market-icon") if int(item["has_icon"]) else ""
    return f"""
    <article class="market-card">
        <a href="{h(listing_url(id=item_id))}">
            {cover}
            <div class="market-card-body">
                <div class="market-identity">{icon}<h3>{h(name)}</h3></div>
                <span class="market-meta">{h(PACKAGE_TYPES[item["package_type"]])} · {h(item["version"])}</span>
                <p>{h(item["description"])}</p>
                {metrics(item)}
            </div>
        </a>
    </article>"""


def catalog(host, category, sort):
    data = marketplace_data(host, "catalog", type=category, sort=sort)
    tabs = "".join(
        f'<a href="{h(listing_url(type=key, sort=sort))}"{" aria-current=page" if category == key else ""}>{h(label)}</a>'
        for key, label in CATEGORIES.items()
    )
    if category:
        options = "".join(
            f'<option value="{h(key)}"{" selected" if sort == key else ""}>{h(label)}</option>'
            for key, label in SORTS.items()
        )
        sort_form = f"""
        <form class="market-sort" method="get">
            <input type="hidden" name="type" value="{h(category)}">
            <label for="market-sort">Sort by</label>
            <select id="market-sort" name="sort">{options}</select>
            <button type="submit">Apply</button>
        </form>"""
        packages = "".join(package_card(item) for item in data["packages"])
        sections = f'<h2>{h(CATEGORIES[category])}</h2><div class="market-grid">{packages}</div>' if packages else '<p>No packages yet.</p>'
        hero = ""
    else:
        hero = slideshow(data["slides"])
        sort_form = ""
        sections = ""
        for heading in RANKINGS:
            packages = "".join(package_card(item) for item in data["rankings"].get(heading, []))
            if packages:
                sections += f'<section class="market-ranking"><h2>{h(heading)}</h2><div class="market-grid">{packages}</div></section>'
    return f"""
    <header class="market-title market-catalog-header">
        <h1>Marketplace</h1>
        <a class="button market-updates" href="{h(listing_url(view="updates"))}">Updates</a>
    </header>
    {hero}
    <div class="market-controls">
        <nav class="market-tabs" aria-label="Package type">{tabs}</nav>
        {sort_form}
    </div>
    {sections}"""


def release_action(item_id, kind, release, *, version_id="", label):
    if not release.get("manifest_id"):
        return '<p class="market-error">The original Marketplace package ID could not be verified.</p>'
    installed = installed_version(kind, release)
    if installed is not None and not update_available(installed, release):
        return '<span class="market-installed"><i class="fa-solid fa-circle-check" aria-hidden="true"></i> Installed</span>'
    message = minimum_ops_version_message(release.get("minimum_ops_version"))
    if message:
        return f'<p class="market-error">{h(message)}</p>'
    if demo_mode_enabled():
        return ""
    if installed is not None:
        label = "Update"
    token = session.setdefault("marketplace_csrf", secrets.token_urlsafe(32))
    return f"""
    <form method="post" action="{MARKETPLACE}" data-market-install>
        <input type="hidden" name="csrf" value="{h(token)}">
        <input type="hidden" name="id" value="{h(item_id)}">
        <input type="hidden" name="version_id" value="{h(version_id)}">
        <input type="hidden" name="version" value="{h(release["version"])}">
        <button type="submit"><i class="fa-solid fa-download" aria-hidden="true"></i> {h(label)}</button>
    </form>"""


def package_page(host, item_id):
    data = marketplace_data(host, "package", id=item_id)
    item = data["package"]
    name = item["name"]
    kind = item["package_type"]
    reviews = data["reviews"]
    if reviews:
        item["review_count"] = len(reviews)
        item["average_rating"] = sum(int(review["rating"]) for review in reviews) / len(reviews)
    icon = artwork("icon", item_id, style="market-icon") if int(item["has_icon"]) else ""
    cover = artwork("cover", item_id, f"{name} cover image", "market-cover market-preview") if int(item["has_cover"]) else ""
    screenshot = ""
    if int(item.get("has_screenshot") or 0):
        image = artwork("screenshot", item_id, f"{name} screenshot")
        screenshot = f'<div class="market-screenshot">{image}</div>'
    install = release_action(item_id, kind, item, label=f"Add {PACKAGE_TYPES[kind].lower()}")
    size = int(item["size_bytes"])
    size_label = f"{size / 1048576:.1f} MiB" if size >= 1048576 else f"{size / 1024:.1f} KiB" if size >= 1024 else f"{size} B"
    facts = {"Version": item["version"], "Publisher": item["publisher"], "License": item["license_id"],
             "Size": size_label, "File type": "." + kind,
             "Minimum OPS version": item.get("minimum_ops_version")}
    details = "".join(f"<div><dt>{label}</dt><dd>{h(value)}</dd></div>" for label, value in facts.items() if value)
    notes = h(item.get("release_notes") or "")
    releases = ""
    if data["versions"] and not demo_mode_enabled():
        rows = "".join(
            f'<li><div><span>{h(release["version"])}</span>'
            f'<p class="market-notes">{h(release.get("release_notes") or "")}</p></div>'
            f'{release_action(item_id, kind, release, version_id=release["id"], label="Add")}</li>'
            for release in data["versions"]
        )
        releases = f'<section class="market-panel"><h2>Previous versions</h2><ul class="market-releases">{rows}</ul></section>'
    review_html = "".join(
        f'<article class="market-review"><h3>{h(review["username"])}</h3>'
        f'<span class="market-meta"><i class="fa-solid fa-star" aria-hidden="true"></i> {int(review["rating"])}/5</span>'
        f'<p>{h(review["body"])}</p></article>'
        for review in reviews
    )
    return f"""
    <a class="market-back" href="{MARKETPLACE}"><i class="fa-solid fa-arrow-left" aria-hidden="true"></i> Marketplace</a>
    <header class="market-hero market-title">
        <div class="market-identity">{icon}<div>
            <span class="market-meta">{h(PACKAGE_TYPES[kind])}</span>
            <h1>{h(name)}</h1>
            {metrics(item)}
        </div></div>
        {install}
    </header>
    {transfer_status()}
    <nav class="market-tabs market-section-nav" aria-label="Package sections">
        <a href="#overview">Overview</a><a href="#details">Details</a><a href="#reviews">Reviews</a>
    </nav>
    {cover}
    <div class="market-details">
        <section class="market-panel" id="overview">
            <h2>Overview</h2><p>{h(item["description"])}</p>
            {screenshot}
        </section>
        <section class="market-panel" id="details"><h2>Details</h2><dl>{details}</dl></section>
    </div>
    {f'<section class="market-panel"><h2>Release notes</h2><p>{notes}</p></section>' if notes else ""}
    {releases}
    <section class="market-panel" id="reviews"><h2>Reviews</h2>{review_html or '<p>No reviews yet.</p>'}</section>"""


def install_events(host, item_id, version_id, version, logger):
    def event(**data):
        return json.dumps(data) + "\n"

    yield event(status="Connecting to Marketplace…")
    try:
        data = marketplace_data(host, "package", id=item_id)
        item = data["package"]
        release = item
        if version_id:
            release = next((entry for entry in data["versions"] if int(entry["id"]) == version_id), None)
        if release is None or release["version"] != version:
            raise MarketplaceError("The package version changed. Reload the listing and try again.")
        kind = item["package_type"]
        manifest_id = release.get("manifest_id")
        if not isinstance(manifest_id, str) or not manifest_id:
            raise MarketplaceError("This release does not match the original Marketplace package ID.", 409)
        installed = installed_version(kind, release)
        if installed is not None and not update_available(installed, release):
            raise MarketplaceError("This package is already installed.", 409)
        message = minimum_ops_version_message(release.get("minimum_ops_version"))
        if message:
            raise MarketplaceError(message, 409)
        size = int(release["size_bytes"])
        if kind not in PACKAGE_TYPES or size <= 0 or (kind == "opsepm" and size > MAX_MODULE_UPLOAD_BYTES):
            raise MarketplaceError("This package exceeds the allowed size or uses an unsupported format.")

        parameters = {"id": item_id, "expected_version": version}
        if version_id:
            parameters["version_id"] = version_id
        with SpooledTemporaryFile(max_size=1024 * 1024) as package:
            with upstream(host, "download", **parameters) as response:
                if response.headers.get_content_type() != "application/octet-stream":
                    raise MarketplaceError("The Marketplace did not return a package.")
                length = response.getheader("Content-Length")
                if length is not None and length != str(size):
                    raise MarketplaceError("The Marketplace package size did not match the listing.")
                received = 0
                last_progress = -5
                yield event(status="Downloading…", progress=0)
                for chunk in response_chunks(response, size):
                    package.write(chunk)
                    received += len(chunk)
                    progress = received * 100 // size
                    if progress >= last_progress + 5 or progress == 100:
                        yield event(status="Downloading…", progress=progress)
                        last_progress = progress
                if received != size:
                    raise MarketplaceError("The Marketplace download ended before it was complete.")

            yield event(status="Verifying and installing…")
            package.seek(0)
            with install_lock:
                g.pop("marketplace_installed", None)
                installed = installed_version(kind, release)
                if installed is not None and not update_available(installed, release):
                    raise MarketplaceError("This package is already installed.", 409)
                if kind == "opsplugin":
                    key = plugins.upload(package.read(), marketplace_id=manifest_id)
                    destination = "/admin/settings/features?" + urlencode({"review_plugin": key}) + "#plugins"
                else:
                    module, _ = save_uploaded_endpoint_module(
                        FileStorage(package, filename="marketplace.opsepm"), marketplace=True, marketplace_id=manifest_id,
                    )
                    destination = "/admin/endpoint-module-settings#module-" + module
        yield event(redirect=destination)
    except (MarketplaceError, ParseError, tarfile.TarError, ValueError, RuntimeError, EOFError) as exc:
        yield event(error=str(exc) or "The Marketplace package could not be installed.")
    except Exception:
        logger.exception("Marketplace installation failed")
        yield event(error="The Marketplace package could not be installed.")


def handle_request():
    user = require_admin()
    if not isinstance(user, dict):
        return user
    if request.method == "POST":
        if demo_mode_enabled():
            abort(403)
        expected = session.get("marketplace_csrf", "")
        if not expected or not hmac.compare_digest(expected.encode(), request.form.get("csrf", "").encode()):
            abort(403)
        item_id = request.form.get("id", type=int)
        version_id = request.form.get("version_id") or ""
        version = request.form.get("version", "")
        if not item_id or item_id < 1 or (version_id and not re.fullmatch(r"[1-9][0-9]{0,18}", version_id)) or not version:
            abort(400)
        try:
            host = marketplace_host()
        except MarketplaceError as exc:
            return {"error": str(exc)}, exc.status
        return Response(stream_with_context(install_events(host, item_id, int(version_id or 0), version, current_app.logger)),
                        mimetype="application/x-ndjson",
                        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    media = request.endpoint == "marketplace_media"
    summary = request.endpoint == "marketplace_update_summary"
    status = 200
    try:
        host = marketplace_host()
        if summary:
            response = jsonify(update_summary(host) if not demo_mode_enabled() else {"plugins": 0, "modules": {}})
            response.headers["Cache-Control"] = "no-store"
            return response
        if media:
            return media_response(host)
        category = request.args.get("type", "")
        sort = request.args.get("sort", "newest")
        item_id = request.args.get("id", type=int)
        if "id" in request.args and (not item_id or item_id < 1):
            abort(404)
        if item_id:
            body = package_page(host, item_id)
        elif request.args.get("view") == "updates":
            body = updates_page(host)
        else:
            body = catalog(host, category if category in CATEGORIES else "", sort if sort in SORTS else "newest")
    except MarketplaceError as exc:
        if summary:
            return {"error": str(exc)}, exc.status, {"Cache-Control": "no-store"}
        if media:
            return Response(status=exc.status)
        body = f'<h1>Marketplace</h1><p class="market-error" role="alert">{h(exc)}</p>'
        status = exc.status
    except (KeyError, TypeError, ValueError, OverflowError):
        current_app.logger.exception("Invalid Marketplace response")
        if summary:
            return {"error": "The Marketplace returned invalid data."}, 503, {"Cache-Control": "no-store"}
        body = '<h1>Marketplace</h1><p class="market-error" role="alert">The Marketplace returned invalid data.</p>'
        status = 503
    content = f"""
    <link rel="stylesheet" href="/assets/marketplace.css">
    <div class="marketplace">{body}</div>"""
    return legacy_page("Marketplace", legacy_user_context(user), "marketplace", "", content), status
