import os
import re
import tempfile
from html import escape
from pathlib import Path
from threading import Lock

import endpoints


MAX_MODULE_UPLOAD_BYTES = 100 * 1024 * 1024
MODULE_UPLOAD_TMP_DIR = Path(os.getenv("OPS_ENDPOINT_MODULE_UPLOAD_TMP", "/tmp"))
PACKAGE_VERSION = re.compile(r"""
    v?(?:(?P<epoch>[0-9]+)!)?
    (?P<release>[0-9]+(?:\.[0-9]+)*)
    (?:[-_.]?(?P<pre>alpha|beta|preview|pre|rc|a|b|c)[-_.]?(?P<pre_number>[0-9]+)?)?
    (?:(?:-(?P<post_short>[0-9]+))|(?:[-_.]?(?P<post>post|rev|r)[-_.]?(?P<post_number>[0-9]+)?))?
    (?:[-_.]?(?P<dev>dev)[-_.]?(?P<dev_number>[0-9]+)?)?
    (?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?
""", re.VERBOSE | re.IGNORECASE | re.ASCII)
endpoint_package_lock = Lock()
PRERELEASE_ORDER = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "rc": 2, "c": 2, "pre": 2, "preview": 2}


def package_version_key(version):
    match = PACKAGE_VERSION.fullmatch(version.strip()) if isinstance(version, str) else None
    if match is None:
        raise ValueError("Invalid package version.")
    parts = match.groupdict()
    release = [int(number) for number in parts["release"].split(".")]
    while len(release) > 1 and release[-1] == 0:
        release.pop()

    post_number = parts["post_short"] or parts["post_number"]
    post = int(post_number or 0) if post_number is not None or parts["post"] else -1
    dev = (0, int(parts["dev_number"] or 0)) if parts["dev"] else (1, 0)
    if parts["pre"]:
        pre = (PRERELEASE_ORDER[parts["pre"].lower()], int(parts["pre_number"] or 0))
    else:
        pre = (-1, 0) if parts["dev"] and post == -1 else (3, 0)

    local = tuple(
        (1, int(part)) if part.isdecimal() else (0, part)
        for part in re.split(r"[-_.]", parts["local"].lower())
    ) if parts["local"] else ()
    return int(parts["epoch"] or 0), tuple(release), pre, post, dev, local


def minimum_ops_version_message(minimum):
    if minimum is None or minimum == "":
        return ""
    if isinstance(minimum, str):
        minimum = minimum.strip()
        try:
            if package_version_key(endpoints.OPS_VERSION) < package_version_key(minimum):
                return f"Open Paging Server {minimum} or later is required. This server is running {endpoints.OPS_VERSION}."
            return ""
        except ValueError:
            pass
    return "The minimum Open Paging Server version for this release could not be read."


def format_bytes(value):
    value = int(value or 0)
    if value >= 1024 * 1024:
        return f"{value / (1024 * 1024):.1f} MB"
    if value >= 1024:
        return f"{value / 1024:.1f} KB"
    return f"{value} B"


def clean_module_upload_name(name):
    name = Path(str(name or "")).name
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def validate_uploaded_endpoint_module(temp_path, original_name):
    if Path(original_name).suffix.lower() != ".opsepm":
        raise RuntimeError("Only .opsepm endpoint module packages are allowed.")
    if not temp_path.is_file() or temp_path.stat().st_size <= 0:
        raise RuntimeError("Choose a non-empty endpoint module package.")
    if temp_path.stat().st_size > MAX_MODULE_UPLOAD_BYTES:
        raise RuntimeError(f"Endpoint module package is too large. Limit: {format_bytes(MAX_MODULE_UPLOAD_BYTES)}.")
    with open(temp_path, "rb") as handle:
        if handle.read(2) != b"\x1f\x8b":
            raise RuntimeError("The uploaded file is not a valid .opsepm package.")
    package = endpoints.endpoint_package_info(temp_path, extract_if_trusted=True)
    if not package.get("trusted"):
        verification = package.get("verification") or {}
        if verification.get("signature_state") == "unsigned":
            raise RuntimeError(
                "This endpoint module package is unsigned. Input modules also execute code and must include "
                ".signature/cert.pem and .signature/signature.sig from a trusted signer."
            )
        raise RuntimeError(package.get("load_error") or "This module is not signed by a trusted CA.")
    payload_path = Path(package.get("payload_path") or "")
    if not payload_path.is_dir() or not (payload_path / "index.py").is_file():
        raise RuntimeError("Endpoint module package is missing a valid payload/index.py file.")
    manifest = package.get("manifest") or {}
    module = manifest.get("module") or ""
    if not endpoints.safe_module_name(module):
        raise RuntimeError("Endpoint module manifest contains an invalid module id.")
    return package


def save_uploaded_endpoint_module(item, *, marketplace=False, marketplace_id=None):
    from srv.web.app import execute

    if item is None or not item.filename:
        raise RuntimeError("Choose an endpoint module package to upload.")
    clean_name = clean_module_upload_name(item.filename)
    staging_dir = endpoints.MODULE_STORE_DIR if marketplace else MODULE_UPLOAD_TMP_DIR
    staging_dir.mkdir(parents=True, exist_ok=True)
    suffix = ".tmp" if marketplace else ".opsepm"
    handle, tmp_name = tempfile.mkstemp(prefix="ops-endpoint-module-", suffix=suffix, dir=staging_dir)
    os.close(handle)
    temp_path = Path(tmp_name)
    try:
        item.save(temp_path)
        with endpoint_package_lock:
            package = validate_uploaded_endpoint_module(temp_path, clean_name)
            manifest = package.get("manifest") or {}
            module = manifest["module"]
            if marketplace_id is not None and module != marketplace_id:
                raise ValueError("The endpoint module ID does not match the original Marketplace package.")
            endpoints.MODULE_STORE_DIR.mkdir(parents=True, exist_ok=True)
            target = (endpoints.MODULE_STORE_DIR / f"{module}.opsepm").resolve()
            store_root = endpoints.MODULE_STORE_DIR.resolve()
            if store_root not in target.parents:
                raise RuntimeError("Invalid endpoint module install path.")
            if marketplace:
                message = minimum_ops_version_message(manifest.get("minimum_ops_version"))
                if message:
                    raise ValueError(message)
                endpoints.ensure_module_registry_table()
                execute(
                    "INSERT IGNORE INTO endpointmodulesloaded (`dir`, enabled) VALUES (%s, 'false')",
                    (module,),
                )
            temp_path.replace(target)
            endpoints.upsert_module_package_registry(endpoints.discover_endpoint_packages(extract_if_trusted=False))
            return module, manifest.get("name") or module
    finally:
        temp_path.unlink(missing_ok=True)


def uninstall_endpoint_module(module):
    from srv.web.app import execute

    if not endpoints.safe_module_name(module) or module.casefold() in endpoints.BUILTIN_ENDPOINT_MODULES:
        raise ValueError("Only installed endpoint module packages can be uninstalled.")
    with endpoint_package_lock:
        paths = []
        for path in endpoints.endpoint_package_files():
            try:
                package_module = endpoints.endpoint_package_info(path)["module"]
            except Exception:
                package_module = endpoints.package_module_name(path.stem)
            if package_module == module:
                paths.append(path)
        if not paths:
            raise ValueError("This endpoint module package is no longer installed.")

        endpoints.ensure_module_registry_table()
        execute(
            "INSERT INTO endpointmodulesloaded (`dir`, enabled) VALUES (%s,'false') "
            "ON DUPLICATE KEY UPDATE enabled='false'",
            (module,),
        )
        for path in paths:
            path.unlink(missing_ok=True)
        execute(
            "UPDATE endpointmodulesloaded SET package_path=NULL, trusted='false', "
            "signature_state='unsigned', signer=NULL, load_error=NULL, manifest_json=NULL WHERE `dir`=%s",
            (module,),
        )


PACKAGE_UNINSTALL_SCRIPT = """
document.querySelectorAll('[data-uninstall-confirm]').forEach(form => {
    form.addEventListener('submit', event => {
        if (!window.confirm(form.dataset.uninstallConfirm)) event.preventDefault();
    });
});
"""


PACKAGE_UPLOAD_STYLE = '<link rel="stylesheet" href="/assets/package-upload.css">'
PACKAGE_UPLOAD_SCRIPT = """
document.querySelectorAll('[data-package-upload-open]').forEach(button => {
    const dialog = document.getElementById(button.dataset.packageUploadOpen);
    if (!dialog) return;
    button.addEventListener('click', () => dialog.showModal());
    dialog.querySelectorAll('[data-package-upload-close]').forEach(close => {
        close.addEventListener('click', () => dialog.close());
    });
    dialog.addEventListener('click', event => {
        if (event.target === dialog) dialog.close();
    });
    const fileInput = dialog.querySelector('[data-max-upload-bytes]');
    if (fileInput) {
        fileInput.addEventListener('change', () => {
            const file = fileInput.files[0];
            const tooLarge = file && file.size > Number(fileInput.dataset.maxUploadBytes);
            fileInput.setCustomValidity(tooLarge ? 'Choose a file up to ' + fileInput.dataset.uploadLimit + '.' : '');
        });
    }
    if (dialog.querySelector('.package-upload-error')) dialog.showModal();
});
"""


def package_upload_dialog(identifier, title, prompt, extension, limit, file_field, fields="", *, error="", max_bytes=None):
    size_hint = f" Limit: {escape(limit)}." if limit else ""
    error_html = f'<p class="package-upload-error" role="alert">{escape(error)}</p>' if error else ""
    size_attrs = f' data-max-upload-bytes="{max_bytes}" data-upload-limit="{escape(limit)}"' if max_bytes else ""
    return f"""
<dialog id="{identifier}" class="package-upload" aria-labelledby="{identifier}-title">
    <header class="package-upload-header">
        <h2 id="{identifier}-title">{escape(title)}</h2>
        <button class="package-upload-close" type="button" data-package-upload-close aria-label="Close">
            <i class="fa-solid fa-xmark" aria-hidden="true"></i>
        </button>
    </header>
    <form method="post" enctype="multipart/form-data">
        {fields}
        <div class="package-upload-body">
            {error_html}
            <label class="package-upload-picker">
                <i class="fa-solid fa-cloud-arrow-up" aria-hidden="true"></i>
                <span class="package-upload-prompt">{escape(prompt)}</span>
                <span class="package-upload-hint">Allowed: {escape(extension)}.{size_hint}</span>
                <input type="file" name="{file_field}" accept="{escape(extension)}"{size_attrs} required>
            </label>
        </div>
        <div class="package-upload-actions">
            <button class="package-upload-button subtle" type="button" data-package-upload-close>Cancel</button>
            <button class="package-upload-button" type="submit">
                <i class="fa-solid fa-upload" aria-hidden="true"></i> Upload
            </button>
        </div>
    </form>
</dialog>"""
