"""Branding shared by the sign-in and account pages."""

from hashlib import sha256

from flask import url_for

from srv.web import app as web


REQUIRED_MARK = ' <span class="registration-required-mark" aria-hidden="true">*</span>'


def login_input_field(field_id, label, attributes, *, name=None, error="", required_marker=False, suffix="", suffix_hidden=False):
    field_id = web.h(field_id)
    name_attr = f' name="{web.h(name)}"' if name is not None else ""
    descriptions = [f"{field_id}-error"] if error else []
    invalid = ' aria-invalid="true"' if error else ""
    field_class = " input-field-invalid" if error else ""
    message = f'<p class="input-field-error" id="{field_id}-error" role="alert">{web.h(error)}</p>' if error else ""
    suffix_markup = ""
    if suffix:
        field_class += " input-field-with-suffix"
        descriptions.append(f"{field_id}-suffix-help")
        suffix_markup = (
            f'<span class="input-field-suffix" id="{field_id}-suffix" aria-hidden="true"{" hidden" if suffix_hidden else ""}>{web.h(suffix)}</span>'
            f'<span class="registration-visually-hidden" id="{field_id}-suffix-help">'
            f'Leave off the @ sign to use {web.h(suffix)}, or enter your full email address.</span>'
        )
    described = f' aria-describedby="{" ".join(descriptions)}"' if descriptions else ""
    return f"""<div class="input-field{field_class}">
        <input id="{field_id}"{name_attr} placeholder=" " {attributes}{invalid}{described}>
        <label for="{field_id}">{web.h(label)}{REQUIRED_MARK if required_marker else ""}</label>
        {suffix_markup}{message}
    </div>"""


def versioned_asset_url(filename):
    try:
        version = sha256((web.WEB_STATIC_DIR / filename).read_bytes()).hexdigest()[:12]
    except OSError:
        return url_for("static", filename=filename)
    return url_for("static", filename=filename, v=version)


def login_stylesheet_url():
    return versioned_asset_url("login.css")


def login_background_css(settings):
    if not web.low_data_mode_enabled() and web.login_background_asset_path(settings.get("login_background_image")):
        return "url('/assets/file/login-background')"
    return "none"


def login_logo_markup(settings, product):
    if not web.truthy(settings.get("enable_login_logo")):
        return ""
    light = settings.get("login_logo_light") or ""
    dark = settings.get("login_logo_dark") or ""
    alt = web.h(f"{product} logo")
    if web.truthy(settings.get("separate_dark_logo")):
        return (
            '<div class="logo logo-separate">'
            f'<img class="logo-light" src="{web.h(light)}" alt="{alt}">'
            f'<img class="logo-dark" src="{web.h(dark)}" alt="{alt}"></div>'
        )
    return f'<div class="logo"><img src="{web.h(light)}" alt="{alt}"></div>'


def login_banner_markup(settings):
    title = settings.get("login_banner_title") or ""
    message = settings.get("login_banner_message") or ""
    if settings.get("login_banner_enabled") != "1" or not (title or message):
        return ""
    heading = f"<h3>{web.h(title)}</h3>" if title else ""
    body = f"<p>{web.h(message).replace(chr(10), '<br>')}</p>" if message else ""
    return f'<div class="login-banner">{heading}{body}</div>'


LOGIN_LOGO_SCRIPT = """
function adjustLogoPosition() {
    const logo = document.querySelector('.logo');
    if (!logo) return;
    logo.classList.remove('logo-corner');
    if (window.innerWidth <= 768) return;

    requestAnimationFrame(() => {
        const logoRect = logo.getBoundingClientRect();
        const overlaps = Array.from(document.querySelectorAll('.login-banner, .login-box')).some(target => {
            const rect = target.getBoundingClientRect();
            return logoRect.left < rect.right && logoRect.right > rect.left
                && logoRect.top < rect.bottom && logoRect.bottom > rect.top;
        });
        if (logoRect.left < 8 || logoRect.right > window.innerWidth - 8 || overlaps) {
            logo.classList.add('logo-corner');
        }
    });
}

window.addEventListener('load', adjustLogoPosition);
window.addEventListener('resize', adjustLogoPosition);
document.addEventListener('DOMContentLoaded', adjustLogoPosition);
Array.from(document.images).forEach(img => img.addEventListener('load', adjustLogoPosition));
"""
