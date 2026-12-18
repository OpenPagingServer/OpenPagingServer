import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from srv.web.app import *
from srv.web.font_support import (
    FONT_CACHE_LOCK,
    FONT_SIGNATURES,
    FONT_STAGING_PREFIX,
    MAX_FONT_UPLOAD_BYTES,
    SYSTEM_FONT_UPLOAD_DIR,
    FontSanitizerUnavailable,
    InvalidFont,
    font_css_string,
    font_face_css,
    font_sanitizer_executable,
    refresh_system_fonts,
    remove_invalid_managed_fonts,
    sanitize_font,
)
from srv.web.pages.admin.settings.common import settings_page
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename


UPLOAD_FONT_SIGNATURES = {suffix: FONT_SIGNATURES[suffix] for suffix in (".ttf", ".otf")}


def install_uploaded_font(upload):
    if upload is None:
        raise ValueError("Choose a .ttf or .otf font file.")
    original_name = str(upload.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    suffix = Path(original_name).suffix.lower()
    filename = secure_filename(original_name[:-4]) or "font"
    raw = upload.stream.read(MAX_FONT_UPLOAD_BYTES + 1)
    try:
        if suffix not in UPLOAD_FONT_SIGNATURES or len(raw) > MAX_FONT_UPLOAD_BYTES:
            raise InvalidFont()
        signatures = UPLOAD_FONT_SIGNATURES[suffix]
        sanitized = sanitize_font(raw, signatures)
        if len(sanitized) > MAX_FONT_UPLOAD_BYTES or sanitized[:4] not in signatures:
            raise InvalidFont()
    except InvalidFont:
        raise ValueError(f"{original_name or 'The uploaded file'} is not a valid font file.") from None
    with FONT_CACHE_LOCK:
        return _install_sanitized_font(filename, suffix, sanitized)


def _install_sanitized_font(filename, suffix, raw):
    font_dir = SYSTEM_FONT_UPLOAD_DIR
    if font_dir.absolute().resolve() != font_dir.absolute():
        raise RuntimeError("The font storage directory must not be a symbolic link.")
    fc_cache = shutil.which("fc-cache")
    if not fc_cache:
        raise RuntimeError("The web service could not find fc-cache on its PATH.")
    font_dir.mkdir(parents=True, exist_ok=True)
    remove_invalid_managed_fonts()
    stem = filename[:80]
    digest = hashlib.sha256(raw).hexdigest()[:20]
    target = font_dir / f"{stem}-{digest}{suffix}"
    target_preexisting = target.exists()
    with tempfile.TemporaryDirectory(prefix=FONT_STAGING_PREFIX, dir=font_dir) as staging:
        temporary_path = Path(staging) / "font.tmp"
        temporary_path.write_bytes(raw)
        os.chmod(temporary_path, 0o644)
        os.replace(temporary_path, target)
    try:
        result = subprocess.run([fc_cache, "-f", str(font_dir)], capture_output=True, text=True, timeout=30, check=False)
        if result.returncode != 0:
            raise RuntimeError("The font cache could not be refreshed.")
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        if not target_preexisting:
            target.unlink(missing_ok=True)
        raise
    refresh_system_fonts()
    return target


def handle_request():
    user = require_admin()
    if not isinstance(user, dict):
        return user
    csrf_token = session.setdefault("font_upload_csrf", secrets.token_urlsafe(32))
    error = ""
    if request.method == "POST":
        if demo_mode_enabled():
            return jsonify(status="error", message="Demo Mode is enabled.") if request.headers.get("X-Requested-With") == "XMLHttpRequest" else demo_mode_page("Fonts", legacy_user_context(user), "settings", "settings")
        ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
        request.max_content_length = MAX_FONT_UPLOAD_BYTES + 65536
        try:
            if request.content_length and request.content_length > request.max_content_length:
                raise RequestEntityTooLarge()
            supplied_token = request.form.get("csrf_token", "")
            if not secrets.compare_digest(csrf_token.encode(), supplied_token.encode()):
                abort(403)
            installed_path = install_uploaded_font(request.files.get("font_file"))
            if ajax:
                return jsonify(status="success", message=f"Installed {installed_path.name}.")
            return redirect("/admin/settings/fonts?uploaded=1")
        except RequestEntityTooLarge:
            error = "Font files must be 25 MB or smaller."
        except (RuntimeError, ValueError) as exc:
            error = str(exc)
        except (OSError, subprocess.TimeoutExpired):
            error = "The font could not be installed."
        if ajax:
            return jsonify(status="error", message=error), 400
    ctx = legacy_user_context(user)
    fonts = refresh_system_fonts()
    font_rows_list = []
    font_faces = []
    for name, record in sorted(fonts.items(), key=lambda item: item[0].casefold()):
        font_faces.append(font_face_css(name, record))
        preview_style = f' style="font-family:{h(font_css_string(name))},sans-serif"'
        font_rows_list.append(
            f'<tr><td class="font-family"{preview_style}>{h(name)}</td>'
            f'<td class="font-path"{preview_style}>{h(record["path"])}</td>'
            f'<td class="font-sample"{preview_style}>The quick brown fox jumps over the lazy dog. 0123456789</td></tr>'
        )
    font_rows = "".join(font_rows_list)
    if not font_rows:
        message = "No usable fonts were found through fontconfig or in the font directories. Check the web service logs for discovery errors."
        try:
            font_sanitizer_executable()
        except FontSanitizerUnavailable as exc:
            message = str(exc)
        font_rows = f'<tr><td colspan="3">{h(message)}</td></tr>'
    error_html = f'<div id="font-upload-error" class="font-status error" role="alert"{"" if error else " hidden"}>{h(error)}</div>'
    success_html = '<div class="font-status success">Font installed and system font cache refreshed.</div>' if request.args.get("uploaded") == "1" else ""
    font_face_styles = f'<style>{"".join(font_faces)}</style>' if font_faces else ""
    modal_active = " active" if error else ""
    upload_signatures = json.dumps({
        suffix: [int.from_bytes(signature, "big") for signature in sorted(signatures)]
        for suffix, signatures in UPLOAD_FONT_SIGNATURES.items()
    })
    body = f'''<div class="tab-content active fonts-settings">
        {font_face_styles}
        {success_html}
        <div class="info-card">
            <div class="font-toolbar"><button class="button" type="button" onclick="openFontUploadModal()"><i class="fa-solid fa-plus"></i> Upload</button></div>
            <div class="font-table-wrap"><table class="font-table"><thead><tr><th>Font</th><th>Path</th><th>Sample</th></tr></thead><tbody>{font_rows}</tbody></table></div>
        </div>
        <style>
        html{{--fonts-card-bg:#FFF;--fonts-text:#202124;--fonts-muted:#5F6368;--fonts-border:#DADCE0;--fonts-row-border:#E8EAED;--fonts-modal-hover:#F1F3F4;--fonts-upload-bg:#F8FAFD}}
        html[data-theme="dark"]{{--fonts-card-bg:#1E1E1E;--fonts-text:#E8EAED;--fonts-muted:#BBB;--fonts-border:#333;--fonts-row-border:#333;--fonts-modal-hover:#333;--fonts-upload-bg:#2A2A2A}}
        @media(prefers-color-scheme:dark){{html[data-theme="system"]{{--fonts-card-bg:#1E1E1E;--fonts-text:#E8EAED;--fonts-muted:#BBB;--fonts-border:#333;--fonts-row-border:#333;--fonts-modal-hover:#333;--fonts-upload-bg:#2A2A2A}}}}
        .font-status{{padding:12px 14px;margin:0 0 14px;border:1px solid;border-radius:12px}}
        .font-status.error{{background:#FCE8E6;border-color:#F6AEA9;color:#A50E0E}}
        .font-status.success{{background:#E6F4EA;border-color:#CEEAD6;color:#137333}}
        .font-table-wrap{{overflow-x:auto}}
        .font-table{{width:100%;border-collapse:collapse}}
        .font-table th,.font-table td{{padding:12px;text-align:left;vertical-align:middle;border-bottom:1px solid var(--fonts-row-border);overflow-wrap:anywhere}}
        .font-table th{{font-weight:500;color:var(--fonts-muted)}}
        .font-path{{font-size:.86em}}
        .font-sample{{font-size:1.1em;min-width:240px}}
        .font-toolbar{{display:flex;justify-content:flex-start;margin:0 0 12px}}
        .fonts-settings .button{{background:var(--ops-accent);color:var(--ops-on-accent);border:none;border-radius:999px;padding:10px 16px;cursor:pointer;font:inherit;display:inline-flex;align-items:center;gap:8px;text-decoration:none;box-shadow:0 1px 2px rgba(60,64,67,.25)}}
        .fonts-settings .button:hover{{background:var(--ops-accent-hover)}}
        .fonts-settings .button.subtle{{background:transparent;color:var(--fonts-text);border:1px solid var(--fonts-border);box-shadow:none;border-radius:8px}}
        .fonts-settings .button.subtle:hover{{background:var(--fonts-modal-hover)}}
        .modal-backdrop{{display:none;position:fixed;inset:0;background:rgba(32,33,36,.55);z-index:2000;align-items:center;justify-content:center;padding:20px;box-sizing:border-box}}
        .modal-backdrop.active{{display:flex}}
        #font-upload-modal .modal-card{{width:100%;max-width:460px;background:var(--fonts-card-bg);color:var(--fonts-text);border-radius:18px;box-shadow:0 20px 60px rgba(0,0,0,.28);overflow:hidden}}
        .modal-header{{display:flex;align-items:center;justify-content:space-between;padding:18px 20px;border-bottom:1px solid var(--fonts-row-border)}}
        #font-upload-modal .modal-header h2{{margin:0;font-weight:400;font-size:1.25em;color:var(--fonts-text)}}
        .modal-close{{border:none;background:transparent;width:36px;height:36px;border-radius:50%;cursor:pointer;color:var(--fonts-muted);font-size:1.1em}}
        .modal-close:hover{{background:var(--fonts-modal-hover)}}
        .modal-body{{padding:20px}}
        .upload-box{{border:2px dashed var(--fonts-border);border-radius:16px;padding:22px;text-align:center;background:var(--fonts-upload-bg);color:var(--fonts-text)}}
        .upload-box input{{width:100%;margin-top:14px}}
        .upload-box .muted{{margin-top:6px;color:var(--fonts-muted)}}
        .control{{padding:10px;border:1px solid var(--fonts-border);border-radius:8px;font:inherit;box-sizing:border-box;background:var(--fonts-card-bg);color:var(--fonts-text)}}
        .modal-actions{{display:flex;justify-content:flex-end;gap:10px;padding:16px 20px;border-top:1px solid var(--fonts-row-border)}}
        @media(max-width:767px){{.font-table th,.font-table td{{padding:9px;min-width:120px}}.font-sample{{min-width:200px}}}}
        html[data-theme="dark"] .font-status.error{{background:#3B1515;border-color:#6D2A2A;color:#FFCDD2}}
        html[data-theme="dark"] .font-status.success{{background:#14351A;border-color:#2E7D32;color:#C8E6C9}}
        @media(prefers-color-scheme:dark){{html[data-theme="system"] .font-status.error{{background:#3B1515;border-color:#6D2A2A;color:#FFCDD2}}html[data-theme="system"] .font-status.success{{background:#14351A;border-color:#2E7D32;color:#C8E6C9}}}}
        </style>
        <div id="font-upload-modal" class="modal-backdrop{modal_active}" onclick="fontUploadBackdropClick(event)">
            <div class="modal-card">
                <div class="modal-header">
                    <h2>Upload font</h2>
                    <button class="modal-close" type="button" onclick="closeFontUploadModal()"><i class="fa-solid fa-xmark"></i></button>
                </div>
                <form id="font-upload-form" method="post" enctype="multipart/form-data">
                    <div class="modal-body">
                        <input type="hidden" name="csrf_token" value="{h(csrf_token)}">
                        {error_html}
                        <div class="upload-box">
                            <i class="fa-solid fa-cloud-arrow-up" style="font-size:2em;"></i>
                            <div style="margin-top:10px;">Choose a font to upload</div>
                            <div class="muted">Allowed: TTF and OTF. Limit: 25 MB.</div>
                            <input class="control" type="file" name="font_file" accept=".ttf,.otf,font/ttf,font/otf" required>
                        </div>
                    </div>
                    <div class="modal-actions">
                        <button class="button subtle" type="button" onclick="closeFontUploadModal()">Cancel</button>
                        <button class="button" type="submit"><i class="fa-solid fa-upload"></i> Upload</button>
                    </div>
                </form>
            </div>
        </div>
        <script>
        function openFontUploadModal(){{if(blockDemoSettingsChange())return;var modal=document.getElementById('font-upload-modal');if(modal)modal.classList.add('active')}}
        function closeFontUploadModal(){{var modal=document.getElementById('font-upload-modal');if(modal)modal.classList.remove('active')}}
        function fontUploadBackdropClick(event){{if(event.target.id==='font-upload-modal')closeFontUploadModal()}}
        document.addEventListener('keydown',function(event){{if(event.key==='Escape')closeFontUploadModal()}})
        const fontForm = document.getElementById('font-upload-form');
        const fontInput = fontForm.elements.font_file;
        const fontError = document.getElementById('font-upload-error');
        const fontSubmit = fontForm.querySelector('button[type="submit"]');
        const fontSignatures = {upload_signatures};
        fontInput.addEventListener('change', () => {{ fontError.hidden = true; }});
        fontForm.addEventListener('submit', async (event) => {{
            event.preventDefault();
            const file = fontInput.files[0];
            if (!file || fontSubmit.disabled) return;
            fontError.hidden = true;
            fontSubmit.disabled = true;
            try {{
                const signatures = fontSignatures[file.name.slice(-4).toLowerCase()];
                if (!signatures || file.size < 12 || file.size > {MAX_FONT_UPLOAD_BYTES}) {{
                    throw new Error();
                }}
                const data = await file.arrayBuffer();
                const signature = new DataView(data).getUint32(0);
                if (!signatures.includes(signature)) throw new Error();
                await new FontFace('OPSUploadValidation', data).load();
                if (fontInput.files[0] === file) HTMLFormElement.prototype.submit.call(fontForm);
            }} catch (error) {{
                if (fontInput.files[0] === file) {{
                    fontError.textContent = file.name + ' is not a valid font file.';
                    fontError.hidden = false;
                }}
            }} finally {{
                fontSubmit.disabled = false;
            }}
        }});
        </script>
    </div>'''
    return settings_page("Fonts", ctx, "fonts", body)
