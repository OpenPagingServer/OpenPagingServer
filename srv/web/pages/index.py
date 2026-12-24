from srv.web.login_style import (
    LOGIN_LOGO_SCRIPT, login_background_css, login_banner_markup, login_input_field, login_logo_markup,
    login_stylesheet_url, versioned_asset_url,
)
import hmac
import ipaddress
import json
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode

import srv.web.app as web_app
from srv.web.app import *
from srv.web import passkeys

CAPTCHA_PROVIDERS = {"basic", "turnstile", "recaptcha"}
CAPTCHA_DISABLED_VALUES = {"", "disabled", "none", "off", "0", "false"}
CAPTCHA_TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
CAPTCHA_RECAPTCHA_VERIFY_URL = "https://www.google.com/recaptcha/api/siteverify"
BASIC_CAPTCHA_SESSION_KEY = "login_basic_captcha_hash"
BASIC_CAPTCHA_EXPIRES_KEY = "login_basic_captcha_expires"
BASIC_CAPTCHA_TTL_SECONDS = 300


def _setting_bool(data, key):
    return str(data.get(key, "0")) == "1"


def _success_value(value):
    if isinstance(value, bool):
        return value
    try:
        return int(value) == 1
    except Exception:
        return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _attempt_time_value(value):
    if isinstance(value, datetime):
        return value
    try:
        return datetime.strptime(str(value).split(".", 1)[0], "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _consecutive_failed_attempts(ip):
    rows = query_all(
        "SELECT success FROM login_attempts WHERE ip=%s ORDER BY attempt_time DESC LIMIT 200",
        (ip,),
    )
    count = 0
    for row in rows:
        if _success_value(row.get("success")):
            break
        count += 1
    return count


def _failed_delay_seconds(ip):
    return min(_consecutive_failed_attempts(ip) * 0.5, 10)


def _sleep_before_login_check(ip):
    time.sleep(1 + _failed_delay_seconds(ip))


def _recent_failed_attempt_times(ip):
    cutoff = datetime.now() - timedelta(seconds=10 + 30)
    rows = query_all(
        "SELECT success, attempt_time FROM login_attempts WHERE ip=%s AND attempt_time >= %s ORDER BY attempt_time ASC",
        (ip, cutoff),
    )
    times = []
    for row in rows:
        if _success_value(row.get("success")):
            continue
        attempt_time = _attempt_time_value(row.get("attempt_time"))
        if attempt_time is not None:
            times.append(attempt_time)
    return times


def _ip_rate_limited(ip):
    now = datetime.now()
    failed_times = _recent_failed_attempt_times(ip)
    for latest in failed_times:
        window_start = latest - timedelta(seconds=10)
        count = sum(1 for attempt_time in failed_times if window_start <= attempt_time <= latest)
        if count >= 3 and now < latest + timedelta(seconds=30):
            return True
    return False


def _fake_salt(username):
    return hashlib.sha256(("missing-user:" + username + ":" + app.secret_key).encode()).hexdigest()


def _can_use_local_login_record(user_row):
    return str((user_row or {}).get("auth_provider") or "local").strip().lower() == "local"


def _record_login_attempt(ip, username, success, user_agent):
    execute(
        "INSERT INTO login_attempts (ip, username, success, attempt_time, user_agent) VALUES (%s,%s,%s,NOW(),%s)",
        (ip, username, 1 if success else 0, user_agent),
    )


def _invalid_login_response():
    return jsonify(success=False, message="Invalid username or password.")


def _captcha_failed_response():
    return jsonify(success=False, message="CAPTCHA verification failed.")


def _captcha_provider(data):
    provider = str((data or {}).get("login_captcha_provider") or "disabled").strip().lower()
    if provider in CAPTCHA_DISABLED_VALUES:
        return ""
    return provider if provider in CAPTCHA_PROVIDERS else ""


def _captcha_site_key(data):
    return str((data or {}).get("login_captcha_site_key") or "").strip()


def _captcha_secret_key(data):
    return str((data or {}).get("login_captcha_secret_key") or "").strip()


def _client_ip_is_external(ip):
    try:
        return ipaddress.ip_address(str(ip or "").strip()).is_global
    except ValueError:
        return True


def _captcha_required(data, ip):
    provider = _configured_captcha_provider(data)
    if not provider:
        return ""
    if str((data or {}).get("login_captcha_external_only", "1")) == "1" and not _client_ip_is_external(ip):
        return ""
    return provider


def _configured_captcha_provider(data):
    provider = _captcha_provider(data)
    if provider in {"turnstile", "recaptcha"} and not (_captcha_site_key(data) and _captcha_secret_key(data)):
        return ""
    return provider


def _basic_captcha_hash(value):
    normalized = str(value or "").strip().lower()
    return hashlib.sha256((normalized + "|" + app.secret_key).encode()).hexdigest()


def _verify_basic_captcha(value):
    expected = session.pop(BASIC_CAPTCHA_SESSION_KEY, "")
    expires_raw = session.pop(BASIC_CAPTCHA_EXPIRES_KEY, "0")
    try:
        expires_at = float(expires_raw)
    except (TypeError, ValueError):
        expires_at = 0
    if not expected or time.time() > expires_at:
        return False
    return hmac.compare_digest(str(expected), _basic_captcha_hash(value))


def _siteverify(url, secret, token, ip):
    payload = {
        "secret": secret,
        "response": token,
    }
    if ip and _client_ip_is_external(ip):
        payload["remoteip"] = ip
    request_body = urlencode(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=request_body,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "OpenPagingServer/0.3.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            result = json.loads(response.read().decode("utf-8", errors="replace"))
        return _success_value(result.get("success"))
    except (OSError, urllib.error.URLError, ValueError, json.JSONDecodeError):
        return False


def _verify_captcha(data, ip):
    provider = _captcha_required(data, ip)
    if not provider:
        return True
    token = (
        request.form.get("captcha_response")
        or request.form.get("cf-turnstile-response")
        or request.form.get("g-recaptcha-response")
        or ""
    ).strip()
    if not token:
        return False
    if provider == "basic":
        return _verify_basic_captcha(token)
    if provider == "turnstile":
        return _siteverify(CAPTCHA_TURNSTILE_VERIFY_URL, _captcha_secret_key(data), token, ip)
    if provider == "recaptcha":
        return _siteverify(CAPTCHA_RECAPTCHA_VERIFY_URL, _captcha_secret_key(data), token, ip)
    return True


def _captcha_markup(provider, site_key):
    if provider == "basic":
        return """
        <div class="captcha-section" data-provider="basic">
          <div class="basic-captcha-row">
            <img id="basic-captcha-image" src="/login/basic-captcha.svg" alt="CAPTCHA image" />
            <button type="button" class="basic-captcha-refresh" onclick="refreshBasicCaptcha()" aria-label="Refresh CAPTCHA"><i class="fa-solid fa-rotate-right"></i></button>
          </div>
          <div class="input-field captcha-answer-field">
            <input type="text" id="captcha-basic-response" placeholder=" " autocomplete="off" required />
            <label for="captcha-basic-response">CAPTCHA Text</label>
          </div>
        </div>"""
    if provider == "turnstile":
        return f"""
        <div class="captcha-section" data-provider="turnstile">
          <div class="cf-turnstile" data-sitekey="{h(site_key)}"></div>
        </div>"""
    if provider == "recaptcha":
        return f"""
        <div class="captcha-section" data-provider="recaptcha">
          <div class="g-recaptcha" data-sitekey="{h(site_key)}"></div>
        </div>"""
    return ""


def _captcha_script_tag(provider):
    if provider == "turnstile":
        return '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>'
    if provider == "recaptcha":
        return '<script src="https://www.google.com/recaptcha/api.js" async defer></script>'
    return ""


def _passkey_login_allowed(data, enforced_upgrade):
    if enforced_upgrade:
        return False
    provider = configured_identity_provider(data)
    if provider == "local":
        return True
    if provider == "ldap":
        return identity_provider_settings(data)["ldap_local_login_fallback"] == "1"
    return request.args.get("local") == "1" and (
        identity_local_login_allowed(data) or sso_failure_count() >= 2
    )


def _complete_login(user, provider, data):
    clear_sso_failure_state()
    begin_web_login_session(user, provider)
    redirect_target = post_login_redirect_target(user, provider)
    if demo_mode_active() and demo_mode_maintenance_username_matches(user["username"]):
        session[DEMO_MODE_MAINTENANCE_SESSION_KEY] = "1"
        session[DEMO_MODE_MAINTENANCE_PENDING_KEY] = "1"
        demo_mode_maintenance_touch()
        return jsonify(success=True, maintenance_popup=True, maintenance=demo_mode_maintenance_state(data), redirect=redirect_target)
    return jsonify(success=True, redirect=redirect_target)


def _handle_passkey_login(action, data, enforced_upgrade, ip, user_agent, desktop_request_id=None):
    if not desktop_request_id and not _passkey_login_allowed(data, enforced_upgrade):
        return jsonify(success=False, message="Local sign-in is unavailable."), 403
    try:
        if action == "start":
            if not _verify_captcha(data, ip):
                return _captcha_failed_response()
            return passkeys.options_response(passkeys.start_login(desktop_request_id))
        if action == "finish":
            user = passkeys.finish_login(request.form.get("credential", ""), data, desktop_request_id)
            _record_login_attempt(ip, user["username"], True, user_agent)
            if desktop_request_id:
                session.pop(DESKTOP_PASSKEY_SESSION_KEY, None)
                if user_requires_password_change(user, "local"):
                    message = "Change your password on the website before signing in to the desktop app."
                    fail_desktop_sso_request(desktop_request_id, message)
                    return jsonify(success=False, message=message), 403
                if not complete_desktop_sso_request(desktop_request_id, user, "local", passkey=True):
                    return jsonify(success=False, message="Start passkey sign-in again from the desktop app."), 410
                target = desktop_sso_finish_redirect(desktop_request_id).location
                return jsonify(success=True, redirect=target)
            return _complete_login(user, "local", data)
        return jsonify(success=False, message="Invalid passkey request."), 400
    except (passkeys.WebAuthnException, passkeys.PasskeyError, ValueError, TypeError):
        if action == "finish":
            _record_login_attempt(ip, "", False, user_agent)
            return jsonify(success=False, message="Could not sign in with this passkey. Try again."), 400
        return jsonify(success=False, message="Could not start passkey sign-in."), 400


def handle_request():
    from srv.web.registration import (
        LOGIN_RESEND_SESSION_KEY, available as registration_available, login_verification_required,
        resend_login_verification,
    )

    login_error = ""
    reauth_user = None
    enforced_reauth_user = None
    try:
        ctx = product_context()
        data = ctx["settings"]
        if (BASE_DIR / ".oobe").is_file():
            row = query_one("SELECT COUNT(*) AS count FROM users")
            if row and int(row["count"]) == 0:
                return redirect("/oobe/")
    except Exception as exc:
        ctx = {"product_name": "Open Paging Server", "favicon": "", "settings": {}}
        data = {}
        login_error = "Initialization failed: " + str(exc)

    desktop_only = request.args.get("desktop_passkey") == "1"
    desktop_request_id = None
    if desktop_only:
        desktop_request_id = session.get(DESKTOP_PASSKEY_SESSION_KEY)
        if (
            not passkeys.AVAILABLE or not passkeys.local_passkey_login_allowed(data)
            or not desktop_request_id or not desktop_sso_request_pending(desktop_request_id, passkey=True)
        ):
            message = "Start passkey sign-in again from the desktop app."
            if request.method == "POST":
                return jsonify(success=False, message=message), 410
            return desktop_sso_finish_redirect(desktop_request_id, ok=False, message=message)
    maintenance_popup_open = not desktop_only and demo_mode_active() and demo_mode_maintenance_popup_pending()
    maintenance_state = demo_mode_maintenance_state(data) if maintenance_popup_open else None

    if not desktop_only and session.get("user_id") not in (None, "") and not maintenance_popup_open:
        user_check = current_user()
        if (
            isinstance(user_check, dict)
            and user_check
            and getattr(g, "ops_soft_logout", False)
            and enforced_auto_login_context()
        ):
            enforced_reauth_user = user_check
        if isinstance(user_check, dict) and user_check and not getattr(g, "ops_soft_logout", False):
            return redirect(take_login_redirect() or "/dashboard")
        if (
            isinstance(user_check, dict)
            and user_check
            and getattr(g, "ops_soft_logout", False)
            and truthy(request.args.get("reauth"))
        ):
            reauth_user = user_check

    if request.method == "POST":
        if desktop_only and not request.form.get("passkey_action"):
            return jsonify(success=False, message="Use a passkey to complete this desktop sign-in."), 400
        if "resend_verification" in request.form:
            return resend_login_verification(data)
        passkey_action = request.form.get("passkey_action")
        if passkey_action and not passkeys.AVAILABLE:
            return jsonify(success=False, message="Passkeys are unavailable on this server."), 503
        ip = request.remote_addr or ""
        ua = request.headers.get("User-Agent", "unknown")
        _sleep_before_login_check(ip)

        try:
            if _ip_rate_limited(ip):
                if passkey_action:
                    return jsonify(success=False, message="Too many attempts. Please wait and try again."), 429
                return _invalid_login_response()

            if passkey_action:
                return _handle_passkey_login(passkey_action, data, bool(enforced_reauth_user), ip, ua, desktop_request_id)

            if "get_challenge" in request.form:
                session.pop(LOGIN_RESEND_SESSION_KEY, None)
                username = str(
                    (enforced_reauth_user or {}).get("username")
                    or request.form.get("username", "")
                ).strip()
                session["temp_user"] = username
                forced_mode = str(request.form.get("login_mode") or "").strip().lower()
                provider = "local" if forced_mode == "local" else configured_identity_provider(data)
                session["temp_auth_mode"] = provider
                if provider == "ldap":
                    session.pop("temp_challenge", None)
                    return jsonify(success=True, mode="ldap")
                user = query_one("SELECT salt, auth_provider FROM users WHERE username=%s OR email=%s LIMIT 1", (username, username))
                challenge = secrets.token_hex(32)
                session["temp_challenge"] = challenge
                use_fake_salt = demo_mode_maintenance_block_enabled(data) and not demo_mode_maintenance_username_matches(username)
                salt = _fake_salt(username) if use_fake_salt else (user["salt"] if user and _can_use_local_login_record(user) and user.get("salt") is not None else _fake_salt(username))
                return jsonify(success=True, mode="local", salt=salt, challenge=challenge)

            if "response" in request.form or "password" in request.form:
                if not _verify_captcha(data, ip):
                    session.pop("temp_challenge", None)
                    session.pop("temp_user", None)
                    session.pop("temp_auth_mode", None)
                    return _captcha_failed_response()
                username = session.get("temp_user", "")
                auth_mode = session.get("temp_auth_mode") or configured_identity_provider(data)
                challenge = session.get("temp_challenge", "")
                local_user = local_user_record(username)
                if demo_mode_maintenance_block_enabled(data) and not demo_mode_maintenance_username_matches((local_user or {}).get("username") or username):
                    _record_login_attempt(ip, username, False, ua)
                    session.pop("temp_challenge", None)
                    session.pop("temp_user", None)
                    session.pop("temp_auth_mode", None)
                    return jsonify(success=False, message="This demo server is currently in maintenance mode by a clerk or system administrator. Please try again later. We apologize for any inconvenience.")
                pending_user = None
                if auth_mode == "ldap":
                    password = request.form.get("password", "")
                    result = authenticate_user_credentials(username, password, data)
                    authed_user = result.get("user") if result.get("ok") else None
                    ok = bool(authed_user)
                    if not ok and str(result.get("reason") or "").strip().lower() == "denied":
                        session.pop("temp_challenge", None)
                        session.pop("temp_user", None)
                        session.pop("temp_auth_mode", None)
                        return jsonify(success=False, message=str(result.get("error") or identity_access_denied_message(data)))
                    if (
                        not ok and local_user and not email_sign_in_allowed(local_user)
                        and _can_use_local_login_record(local_user) and not user_account_is_expired(local_user)
                        and should_try_local_fallback(identity_provider_settings(data), result)
                        and verify_local_password(password, local_user)
                    ):
                        pending_user = local_user
                else:
                    expected = hashlib.sha256(((local_user or {}).get("password", "") + challenge).encode()).hexdigest() if local_user and challenge else ""
                    ok = bool(local_user and _can_use_local_login_record(local_user) and challenge and request.form.get("response") == expected)
                    if ok and not email_sign_in_allowed(local_user):
                        pending_user = local_user
                        ok = False
                    authed_user = local_user if ok else None
                _record_login_attempt(ip, username, ok, ua)
                if pending_user:
                    session.pop("temp_challenge", None)
                    session.pop("temp_user", None)
                    session.pop("temp_auth_mode", None)
                    return login_verification_required(data, pending_user)
                if auth_mode == "ldap" and result.get("reason") == "password_expired":
                    config = identity_provider_settings(data)
                    return_path = take_login_redirect()
                    session.clear()
                    if return_path:
                        session["login_return_path"] = return_path
                    session["ldap_password_pending"] = {
                        "dn": result["dn"],
                        "directory": [config["ldap_server_address"], config["ldap_base_dn"]],
                        "expires": time.time() + 300,
                        "nonce": secrets.token_urlsafe(24),
                    }
                    return jsonify(success=True, redirect="/login/ldap-password")
                if ok:
                    auth_provider = result.get("provider") if auth_mode == "ldap" else "local"
                    return _complete_login(authed_user, auth_provider, data)
                session.pop("temp_challenge", None)
                session.pop("temp_user", None)
                session.pop("temp_auth_mode", None)
                return _invalid_login_response()

            return _invalid_login_response()
        except Exception:
            if passkey_action:
                app.logger.exception("Passkey sign-in failed")
                return jsonify(success=False, message="Passkey sign-in is temporarily unavailable."), 500
            return _invalid_login_response()

    product_name = data.get("product_name") or "Open Paging Server"
    g.offline_product_name = product_name
    login_accent, login_accent_hover, login_on_accent = ACCENT_COLORS[accent_color_key(request.cookies.get(ACCENT_COLOR_COOKIE))]
    favicon = data.get("favicon") or ""
    identity_provider = configured_identity_provider(data)
    redirect_provider = identity_provider in REDIRECT_IDENTITY_PROVIDER_VALUES
    sso_error = str(request.args.get("sso_error") or "").strip().lower()
    sso_error_detail = pop_sso_error_detail()
    local_mode = redirect_provider and str(request.args.get("local") or "").strip() == "1"
    local_login_button_enabled = redirect_provider and (
        identity_local_login_allowed(data) or sso_error == "cancelled" or sso_failure_count() >= 2
    )
    enforced_upgrade = bool(enforced_reauth_user and enforced_auto_login_context())
    show_local_login_form = enforced_upgrade or identity_provider in {"local", "ldap"} or local_mode
    reauth_identity = str((reauth_user or {}).get("username") or (reauth_user or {}).get("email") or "").strip()
    show_registration = not desktop_only and session.get("user_id") in (None, "") and registration_available(data)
    sso_auto_redirect = (redirect_provider and identity_redirect_auto_enabled(data) and not local_mode and not sso_error
                         and not enforced_upgrade and not show_registration and not desktop_only)
    login_background = login_background_css(data)
    client_ip = request.remote_addr or ""
    captcha_provider = _captcha_required(data, client_ip) if desktop_only or (show_local_login_form and not enforced_upgrade) else ""
    captcha_site_key = _captcha_site_key(data)
    captcha_html = _captcha_markup(captcha_provider, captcha_site_key)
    captcha_script = _captcha_script_tag(captcha_provider)
    demo_mode_html = ""
    if demo_mode_active():
        demo_mode_html = """
        <div class="demo-mode-login">
          <i class="fa-solid fa-bag-shopping"></i>
          <span>Demo Mode</span>
        </div>"""
    developer_badge = getattr(web_app, "developer_mode_login_badge", None)
    developer_badge_html = developer_badge() if developer_badge is not None else ""
    desktop_settings_login_visible = bool(session.get("desktop_client"))
    desktop_settings_login_html = (
        '<button type="button" id="login-app-settings-btn" class="desktop-app-settings-btn login-app-settings-btn"'
        + ('' if desktop_settings_login_visible else ' style="display:none;"')
        + '><span class="nav-icon"><i class="fa-solid fa-sliders"></i></span>'
        + '<span class="nav-label">App Settings</span></button>'
    )

    maintenance_popup_html = """
    <div id="maintenance-popup-overlay" class="maintenance-popup-overlay">
      <div class="maintenance-popup" role="dialog" aria-modal="true" aria-labelledby="maintenancePopupTitle">
        <h3 id="maintenancePopupTitle">Demo Mode Maintenance</h3>
        <div class="maintenance-option-row">
          <label class="maintenance-checkbox-label" for="maintenance-block-users">Block non-maintenance users</label>
          <input type="checkbox" id="maintenance-block-users" />
        </div>
        <div class="maintenance-save-row">
          <button type="button" id="maintenance-save-btn" class="maintenance-action-btn secondary">Save</button>
        </div>
        <div id="maintenance-popup-status" class="maintenance-popup-status" aria-live="polite"></div>
        <div class="maintenance-actions">
          <button type="button" id="maintenance-enter-btn" class="maintenance-action-btn">Enter Web</button>
          <button type="button" id="maintenance-restart-btn" class="maintenance-action-btn danger">Restart OPS Systemd</button>
          <button type="button" id="maintenance-reboot-btn" class="maintenance-action-btn danger">Reboot Server</button>
        </div>
      </div>
    </div>"""

    favicon_html = f'<link rel="icon" href="{h(favicon)}" type="image/x-icon">' if favicon else ""
    logo_html = login_logo_markup(data, product_name)
    banner_html = login_banner_markup(data)

    local_login_switch = ""
    if redirect_provider and not show_local_login_form and local_login_button_enabled:
        local_login_switch = '<button type="button" class="text-action" onclick="showLocalLogin()">LOGIN (Local)</button>'
    sso_retry_html = ""
    if redirect_provider and not show_local_login_form and sso_error in {"failed", "denied"}:
        sso_error_title = "Access denied" if sso_error == "denied" else "Login failed"
        sso_error_message = (
            h(sso_error_detail or identity_access_denied_message(data))
            if sso_error == "denied"
            else "Unable to connect to identity provider for login"
        )
        sso_retry_html = """
        <div class="sso-error-title">""" + sso_error_title + """</div>
        <div class="sso-error-message">""" + sso_error_message + """</div>""" + (
            f'<div class="sso-error-detail">{h(sso_error_detail)}</div>' if sso_error == "failed" and sso_error_detail else ""
        )
    local_back_button = ""
    if redirect_provider and show_local_login_form and not enforced_upgrade:
        local_back_button = '<button type="button" class="text-action" onclick="showSsoOptions()">Back</button>'
    enforced_identity = str((enforced_reauth_user or {}).get("username") or reauth_identity or "")
    username_attrs = ' readonly aria-readonly="true" class="enforced-identity"' if enforced_upgrade else ""
    account_links = []
    show_passkey_login = desktop_only or (
        passkeys.AVAILABLE and show_local_login_form and _passkey_login_allowed(data, enforced_upgrade)
    )
    if show_passkey_login:
        account_links.append(
            '<button type="button" class="text-action login-account-link" id="login-passkey" hidden>'
            '<i class="fa-solid fa-key" aria-hidden="true"></i>Login with Passkey</button>'
        )
    if show_registration:
        account_links.append(
            '<a class="text-action login-account-link" href="/register">'
            '<i class="fa-solid fa-user-plus" aria-hidden="true"></i>Register</a>'
        )
    if show_local_login_form and not enforced_upgrade:
        from srv.web.account_email import available as account_email_available

        if account_email_available(data, "reset"):
            account_links.append(
                '<a class="text-action login-account-link" href="/account/email/reset">'
                '<i class="fa-solid fa-circle-question" aria-hidden="true"></i>Forgot password?</a>'
            )
    account_actions = f'<div class="login-account-actions">{"".join(account_links)}</div>' if account_links else ""
    if desktop_only:
        login_box_inner = f"""
        <h2>Sign in to the desktop app</h2>
        {captcha_html}
        {account_actions}
        <p id="login-error" class="error" role="status" data-desktop-passkey></p>"""
    elif show_local_login_form:
        username_value = h(enforced_identity if enforced_upgrade else reauth_identity)
        username_field = login_input_field("username", "Username or Email", f'type="text" value="{username_value}"{username_attrs} required')
        password_field = login_input_field("pw", "Password", 'type="password" required')
        login_box_inner = f"""
        <h2>Login</h2>
        {username_field}
        {password_field}
        {captcha_html}
        <button id="login-button" onclick="startLogin()">Login</button>
        {account_actions}
        {local_back_button}
        <p id="login-error" class="error" role="status">{h(login_error)}</p>"""
    else:
        sso_button_label = "LOGIN (SSO)" if local_login_button_enabled else "LOGIN"
        if sso_error in {"failed", "denied"}:
            sso_button_label = "Retry"
        login_box_inner = f"""
        <h2>Login</h2>
        {sso_retry_html}
        <button id="sso-login-button" onclick="startSsoLogin()">{h(sso_button_label)}</button>
        {local_login_switch}
        {account_actions}
        <p id="login-error" class="error">{h(login_error)}</p>"""

    guest_links = ""
    if not desktop_only and guest_receiver_enabled(data) and session.get("user_id") in (None, ""):
        links = plugin_sidebar_links()
        if links:
            guest_links = f'<nav class="login-guest-links" aria-label="Guest plugins">{"".join(links)}</nav>'

    verification_prompt = ""
    if show_local_login_form:
        cancel_url = "/login?local=1" if local_mode else "/login"
        verification_prompt = f"""
        <section id="login-verification-prompt" aria-labelledby="login-verification-title" hidden>
          <i class="fa-regular fa-envelope login-verification-icon" aria-hidden="true"></i>
          <h2 id="login-verification-title" tabindex="-1">Verify your email address before signing in</h2>
          <button type="button" id="login-resend-verification" onclick="resendVerificationEmail()">Resend verification email</button>
          <p id="login-resend-status" role="status" hidden></p>
          <a class="text-action" href="{h(cancel_url)}">Cancel</a>
        </section>"""

    body = f"""<!DOCTYPE html>
<html lang="en" class="{'no-wallpaper' if login_background == 'none' else ''}" style="--ops-accent:{login_accent};--ops-accent-hover:{login_accent_hover};--ops-on-accent:{login_on_accent};--ops-login-background:{login_background}">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>Login - {h(product_name)}</title>
    {favicon_html}
    <link href="/bundled-assets/fontawesome/css/all.min.css" rel="stylesheet"/>
    <script src="https://cdn.jsdelivr.net/npm/js-sha256@0.9.0/src/sha256.min.js"></script>
    {f'<script defer src="{h(versioned_asset_url("passkeys.js"))}"></script>' if show_passkey_login else ''}
    {captcha_script}
    <link rel="stylesheet" href="{h(login_stylesheet_url())}">
    <style>
      .desktop-login-back-btn {{ position:fixed; top:16px; left:16px; z-index:4; min-width:88px; height:40px; padding:0 16px; border:0; border-radius:20px; background:#e8def8; color:#1d192b; font:500 14px var(--ops-ui-font, "Roboto","Segoe UI",sans-serif); cursor:pointer; align-items:center; justify-content:center; gap:10px; box-shadow:0 1px 3px rgba(0,0,0,.18); transition:background-color .15s ease,box-shadow .15s ease; }}
      .desktop-login-back-btn:not([hidden]) {{ display:inline-flex; }}
      .desktop-login-back-btn:hover {{ background:#d0bcff; box-shadow:0 2px 6px rgba(0,0,0,.22); }}
      .desktop-login-back-btn:focus-visible {{ outline:3px solid var(--ops-accent); outline-offset:3px; }}
      @media (prefers-color-scheme: dark) {{ .desktop-login-back-btn {{ background:#4a4458; color:#f4efff; }} .desktop-login-back-btn:hover {{ background:#625b71; }} }}
      .background-slideshow {{ position: fixed; top: 0; left: 0; width: 100%; height: 100%; z-index: 0; }}
      @media (max-width: 768px) {{ .background-slideshow {{ display: none; }} }}
      .input-field input.enforced-identity {{ background:#d6d6d6; color:#666; cursor:not-allowed; padding-left:8px; padding-right:8px; border-radius:4px 4px 0 0; }}
      .captcha-section {{ width: 100%; margin: 0 0 18px 0; display: flex; flex-direction: column; align-items: center; gap: 12px; }}
      .basic-captcha-row {{ display: flex; align-items: center; justify-content: center; gap: 8px; width: 100%; }}
      .basic-captcha-row img {{ width: 220px; max-width: calc(100% - 50px); height: 70px; border: 1px solid #ccc; border-radius: 4px; background: #f5f5f5; }}
      .login-box .basic-captcha-refresh {{ width: 42px; height: 42px; padding: 0; flex: 0 0 42px; border-radius: 4px; font-size: 16px; text-transform: none; }}
      .captcha-answer-field {{ width: 100%; margin-bottom: 0; }}
      .cf-turnstile, .g-recaptcha {{ max-width: 100%; }}
      .login-box button.loading {{ pointer-events: none; background-color: var(--ops-accent-hover); }}
      .loading-circle {{ width: 24px; height: 24px; border: 2px solid rgba(255,255,255,0.3); border-top: 2px solid #fff; border-radius: 50%; animation: spin 1s linear infinite; position: absolute; }}
      @keyframes spin {{ from {{ transform: rotate(0deg); }} to {{ transform: rotate(360deg); }} }}
      .sso-error-title {{ color: #d32f2f; font-size: 1em; font-weight: 600; margin-bottom: 6px; }}
      .sso-error-message {{ color: #555; font-size: 0.92em; line-height: 1.4; margin-bottom: 16px; }}
      .sso-error-detail {{ color: #5f6368; font-size: 0.84em; line-height: 1.45; margin: -6px 0 16px 0; overflow-wrap: anywhere; }}
      .demo-mode-login {{ position: fixed; left: 50%; bottom: 24px; transform: translateX(-50%); z-index: 2; color: #000; font-size: 0.95em; display: flex; align-items: center; justify-content: center; gap: 8px; }}
      .maintenance-popup-overlay {{ display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.72); z-index: 10; align-items: center; justify-content: center; padding: 20px; box-sizing: border-box; }}
      .maintenance-popup-overlay.active {{ display: flex; }}
      .maintenance-popup {{ width: min(460px, 100%); background: #fff; border-radius: 10px; padding: 24px; box-shadow: 0 18px 45px rgba(0,0,0,0.35); text-align: left; }}
      .maintenance-popup h3 {{ margin: 0 0 18px 0; color: var(--ops-accent); font-weight: 500; }}
      .maintenance-option-row {{ display: flex; align-items: center; justify-content: space-between; gap: 16px; margin-bottom: 12px; }}
      .maintenance-checkbox-label {{ font-size: 15px; color: #333; }}
      .maintenance-save-row {{ margin-bottom: 16px; }}
      .maintenance-popup-status {{ min-height: 20px; font-size: 0.92em; margin-bottom: 14px; color: #555; }}
      .maintenance-popup-status.success {{ color: #2e7d32; }}
      .maintenance-popup-status.error {{ color: #c62828; }}
      .maintenance-actions {{ display: flex; flex-direction: column; gap: 10px; }}
      .maintenance-action-btn {{ width: 100%; padding: 12px; border: none; border-radius: 4px; cursor: pointer; font-size: 15px; text-transform: uppercase; background: var(--ops-accent); color: #fff; }}
      .maintenance-action-btn.secondary {{ width: auto; min-width: 120px; background: #5f6368; }}
      .maintenance-action-btn.danger {{ background: #c62828; }}
      @media (prefers-color-scheme: dark) {{
        .basic-captcha-row img {{ background: #2a2a2a; border-color: #555; }}
        .sso-error-title {{ color: #ffcdd2; }}
        .sso-error-message {{ color: #bbb; }}
        .sso-error-detail {{ color: #d0d0d0; }}
        .demo-mode-login {{ color: #fff; }}
        .maintenance-popup {{ background: #1e1e1e; }}
        .maintenance-popup h3 {{ color: #fff; }}
        .maintenance-checkbox-label {{ color: #e0e0e0; }}
        .maintenance-popup-status {{ color: #bbb; }}
        .maintenance-popup-status.success {{ color: #81c784; }}
        .maintenance-popup-status.error {{ color: #ef9a9a; }}
        .maintenance-action-btn {{ background:var(--ops-accent); color:#fff; }}
        .maintenance-action-btn.secondary {{ background: #5f6368; color: #fff; }}
        .maintenance-action-btn.danger {{ background: #ef5350; color: #fff; }}
      }}
      @media (max-width: 768px) {{ .demo-mode-login {{ position: static; transform: none; margin: 16px 0 10px 0; }} }}
      .login-app-settings-btn {{ position: fixed; top: 16px; right: 16px; z-index: 3; display: inline-flex; align-items: center; gap: 8px; width: auto; height: auto; padding: 8px 14px; background: rgba(255,255,255,0.9); color: #444; border: 1px solid #ddd; border-radius: 6px; font-size: 14px; font-family: var(--ops-ui-font, "Roboto", sans-serif); text-transform: none; cursor: pointer; box-shadow: 0 1px 3px rgba(0,0,0,0.08); transition: background 0.15s ease; }}
      .login-app-settings-btn:hover {{ background: #f0f0f0; }}
      .login-app-settings-btn .nav-icon {{ display: inline-flex; }}
      @media (prefers-color-scheme: dark) {{
        .login-app-settings-btn {{ background: rgba(30,30,30,0.9); color: #e0e0e0; border-color: #444; }}
        .login-app-settings-btn:hover {{ background: #2a2a2a; }}
      }}
    </style>
  <link rel="stylesheet" href="/assets/theme.css"></head>
  <body>
    <button type="button" id="desktop-login-back-btn" class="desktop-login-back-btn" hidden aria-hidden="true" onclick="window.history.back()"><i class="fa-solid fa-arrow-left"></i><span>Back</span></button>
    <div class="background-slideshow"></div>
    {logo_html}
    <div class="center-container">
      {banner_html}
      <div class="login-box">
        <div id="login-form-panel">
          {login_box_inner}
          {guest_links}
        </div>
        {verification_prompt}
      </div>
      {demo_mode_html}
      {developer_badge_html}
    </div>
    {maintenance_popup_html}
    {desktop_settings_login_html}
    <script>
      window.setOpsBackButtonVisible = function(visible) {{
        const button = document.getElementById('desktop-login-back-btn');
        if (!button) return;
        button.hidden = !visible;
        button.setAttribute('aria-hidden', visible ? 'false' : 'true');
      }};

      {LOGIN_LOGO_SCRIPT}

      const captchaProvider = "{captcha_provider}";
      const localLoginMode = {"true" if redirect_provider and show_local_login_form else "false"};
      const autoRedirectSso = {"true" if sso_auto_redirect else "false"};

      (function revealAppSettingsButton() {{
        function reveal() {{
          if (!window.__OPS_DESKTOP_CLIENT__) return;
          const btn = document.getElementById('login-app-settings-btn');
          if (btn) btn.style.display = '';
        }}
        if (document.readyState === 'loading') {{
          document.addEventListener('DOMContentLoaded', reveal);
        }} else {{
          reveal();
        }}
        window.addEventListener('load', reveal);
      }})();
      let maintenanceState = __OPS_MAINTENANCE_STATE__;
      const maintenancePopupInitiallyOpen = __OPS_MAINTENANCE_POPUP_OPEN__;

      function startSsoLogin() {{
        window.location.href = '/login/sso/start';
      }}

      function showLocalLogin() {{
        window.location.href = '/login?local=1';
      }}

      function showSsoOptions() {{
        window.location.href = '/login';
      }}

      function maintenanceElements() {{
        return {{
          overlay: document.getElementById('maintenance-popup-overlay'),
          checkbox: document.getElementById('maintenance-block-users'),
          status: document.getElementById('maintenance-popup-status'),
          restartButton: document.getElementById('maintenance-restart-btn'),
          rebootButton: document.getElementById('maintenance-reboot-btn')
        }};
      }}

      function setMaintenanceStatus(message, kind) {{
        const els = maintenanceElements();
        if (!els.status) return;
        els.status.textContent = message || '';
        els.status.className = 'maintenance-popup-status' + (kind ? ' ' + kind : '');
      }}

      function applyMaintenanceState(state) {{
        maintenanceState = state || {{}};
        const els = maintenanceElements();
        if (els.checkbox) els.checkbox.checked = !!maintenanceState.block_non_maintenance_users;
        if (els.restartButton) els.restartButton.style.display = maintenanceState.can_restart_ops_systemd ? '' : 'none';
        if (els.rebootButton) els.rebootButton.style.display = maintenanceState.show_reboot_server === false ? 'none' : '';
      }}

      function openMaintenancePopup(state) {{
        const els = maintenanceElements();
        applyMaintenanceState(state);
        if (els.overlay) els.overlay.classList.add('active');
      }}

      async function postMaintenanceAction(action, extras) {{
        const payload = new URLSearchParams({{ action: action }});
        Object.entries(extras || {{}}).forEach(([key, value]) => payload.append(key, value));
        const response = await fetch('/demo-mode-maintenance', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/x-www-form-urlencoded' }},
          body: payload
        }});
        const data = await response.json();
        if (data && data.state) applyMaintenanceState(data.state);
        if (data && data.message) setMaintenanceStatus(data.message, data.status === 'success' ? 'success' : 'error');
        if (!data || data.status !== 'success') throw new Error((data && data.message) || 'Maintenance action failed.');
        if (data.redirect) {{
          window.location.href = data.redirect;
        }}
      }}

      function refreshBasicCaptcha() {{
        const image = document.getElementById('basic-captcha-image');
        const input = document.getElementById('captcha-basic-response');
        if (image) image.src = '/login/basic-captcha.svg?ts=' + Date.now() + '-' + Math.random();
        if (input) input.value = '';
      }}

      function captchaPayload() {{
        if (!captchaProvider) return {{}};
        if (captchaProvider === 'basic') {{
          const input = document.getElementById('captcha-basic-response');
          const value = input ? input.value.trim() : '';
          if (!value) throw new Error('Enter the CAPTCHA text.');
          return {{ captcha_provider: captchaProvider, captcha_response: value }};
        }}
        const fieldName = captchaProvider === 'turnstile' ? 'cf-turnstile-response' : 'g-recaptcha-response';
        const field = document.querySelector('[name="' + fieldName + '"]');
        const token = field ? field.value.trim() : '';
        if (!token) throw new Error('Complete the CAPTCHA.');
        return {{ captcha_provider: captchaProvider, captcha_response: token }};
      }}

      function resetCaptcha() {{
        if (captchaProvider === 'basic') {{
          refreshBasicCaptcha();
        }} else if (captchaProvider === 'turnstile' && window.turnstile && typeof window.turnstile.reset === 'function') {{
          window.turnstile.reset();
        }} else if (captchaProvider === 'recaptcha' && window.grecaptcha && typeof window.grecaptcha.reset === 'function') {{
          window.grecaptcha.reset();
        }}
      }}

      let resendVerificationToken = '';

      async function resendVerificationEmail() {{
        const button = document.getElementById('login-resend-verification');
        const status = document.getElementById('login-resend-status');
        if (!button || !status || !resendVerificationToken) return;
        button.disabled = true;
        status.hidden = false;
        status.textContent = 'Sending verification email…';
        try {{
          const response = await fetch('/login', {{
            method: 'POST',
            credentials: 'same-origin',
            body: new URLSearchParams({{resend_verification: resendVerificationToken}}),
          }});
          const result = await response.json();
          status.textContent = result.message;
          if (result.success || response.status === 403) {{
            resendVerificationToken = '';
          }}
        }} catch (e) {{
          status.textContent = 'Unable to resend the verification email. Try again.';
        }} finally {{
          button.disabled = !resendVerificationToken;
        }}
      }}

      function showVerificationPrompt(token) {{
        resendVerificationToken = token || '';
        document.getElementById('login-form-panel').hidden = true;
        document.getElementById('login-verification-prompt').hidden = false;
        document.getElementById('login-resend-verification').disabled = !resendVerificationToken;
        const status = document.getElementById('login-resend-status');
        status.hidden = Boolean(resendVerificationToken);
        status.textContent = resendVerificationToken ? '' : 'Email delivery is unavailable. Contact your administrator.';
        document.getElementById('login-verification-title').focus();
      }}

      async function startLogin() {{
        const usernameField = document.getElementById('username');
        const passwordField = document.getElementById('pw');
        const username = usernameField ? usernameField.value.trim() : '';
        const password = passwordField ? passwordField.value : '';
        const btn = document.getElementById('login-button');
        const err = document.getElementById('login-error');

        if (!btn || !err || btn.disabled) return;

        if (!username || !password) {{
          err.innerText = 'Enter username and password';
          return;
        }}

        let captchaFields = {{}};
        try {{
          captchaFields = captchaPayload();
        }} catch (e) {{
          err.innerText = e.message || 'Complete the CAPTCHA.';
          return;
        }}

        err.innerText = '';
        btn.classList.add('loading');
        btn.innerHTML = '<div class="loading-circle"></div>';

        try {{
          const isDesktopClient = !!window.__OPS_DESKTOP_CLIENT__;
          const enforcedAutoLogin = {str(enforced_upgrade).lower()};
          const loginUrl = new URL('/login', window.location.href);
          const returnPath = new URL(window.location.href).searchParams.get('redirect');
          if (returnPath) loginUrl.searchParams.set('redirect', returnPath);
          if (isDesktopClient) loginUrl.searchParams.set('desktop_client', '1');
          if (enforcedAutoLogin) loginUrl.searchParams.set('enforced_auto_login', '1');
          const loginHeaders = {{ 'Content-Type': 'application/x-www-form-urlencoded' }};
          if (isDesktopClient) loginHeaders['X-OPS-Desktop-Client'] = '1';
          if (enforcedAutoLogin) loginHeaders['X-OPS-Enforced-Auto-Login'] = '1';

          async function parseJsonResponse(response) {{
            const contentType = (response.headers.get('content-type') || '').toLowerCase();
            const bodyText = await response.text();
            if (contentType.indexOf('application/json') !== -1) {{
              try {{
                return JSON.parse(bodyText || '{{}}');
              }} catch (_e) {{
                throw new Error('Login failed: invalid server response.');
              }}
            }}
            if (bodyText && bodyText.trim().startsWith('<!DOCTYPE')) {{
              throw new Error('Login failed: server returned a web page instead of a login response.');
            }}
            throw new Error('Login failed: unexpected server response.');
          }}

          const res1 = await fetch(loginUrl, {{
            method: 'POST',
            credentials: 'same-origin',
            headers: loginHeaders,
            body: new URLSearchParams({{ get_challenge: 1, username: username, login_mode: localLoginMode ? 'local' : '' }})
          }});

          const data1 = await parseJsonResponse(res1);

          if (!data1.success) throw new Error(data1.message || 'Invalid username or password.');

          let proofPayload;
          if (data1.mode === 'ldap') {{
            proofPayload = new URLSearchParams({{ password: password }});
          }} else {{
            const verifier = sha256(password + data1.salt);
            const proof = sha256(verifier + data1.challenge);
            proofPayload = new URLSearchParams({{ response: proof }});
          }}
          Object.entries(captchaFields).forEach(([key, value]) => proofPayload.append(key, value));

          const res2 = await fetch(loginUrl, {{
            method: 'POST',
            credentials: 'same-origin',
            headers: loginHeaders,
            body: proofPayload
          }});

          const data2 = await parseJsonResponse(res2);

          if (data2.success && data2.maintenance_popup) {{
            btn.classList.remove('loading');
            btn.innerHTML = 'Login';
            openMaintenancePopup(data2.maintenance || {{}});
          }} else if (data2.success) {{
            window.location.href = data2.redirect || '/dashboard';
          }} else if (data2.verification_required) {{
            passwordField.value = '';
            btn.classList.remove('loading');
            btn.innerHTML = 'Login';
            showVerificationPrompt(data2.resend_token);
          }} else {{
            throw new Error(data2.message || 'Invalid username or password.');
          }}
        }} catch (e) {{
          err.innerText = e.message || 'Invalid username or password.';
          resetCaptcha();
          btn.classList.remove('loading');
          btn.innerHTML = 'Login';
        }}
      }}

      document.addEventListener('DOMContentLoaded', function() {{
        const usernameInput = document.getElementById('username');
        const passwordInput = document.getElementById('pw');
        if (usernameInput && usernameInput.value && passwordInput) {{
          passwordInput.focus();
        }} else if (usernameInput) {{
          usernameInput.focus();
        }}
        const saveBtn = document.getElementById('maintenance-save-btn');
        const enterBtn = document.getElementById('maintenance-enter-btn');
        const restartBtn = document.getElementById('maintenance-restart-btn');
        const rebootBtn = document.getElementById('maintenance-reboot-btn');
        const checkbox = document.getElementById('maintenance-block-users');
        if (saveBtn) {{
          saveBtn.addEventListener('click', async function() {{
            try {{
              await postMaintenanceAction('save', {{ block_non_maintenance_users: checkbox && checkbox.checked ? '1' : '0' }});
            }} catch (_error) {{}}
          }});
        }}
        if (enterBtn) {{
          enterBtn.addEventListener('click', async function() {{
            try {{
              await postMaintenanceAction('enter_web');
            }} catch (_error) {{}}
          }});
        }}
        if (restartBtn) {{
          restartBtn.addEventListener('click', async function() {{
            try {{
              await postMaintenanceAction('restart_ops_systemd');
            }} catch (_error) {{}}
          }});
        }}
        if (rebootBtn) {{
          rebootBtn.addEventListener('click', async function() {{
            try {{
              await postMaintenanceAction('reboot_server');
            }} catch (_error) {{}}
          }});
        }}
        if (maintenancePopupInitiallyOpen) {{
          openMaintenancePopup(maintenanceState || {{}});
        }}
        if (autoRedirectSso) {{
          startSsoLogin();
        }}
      }});
    </script>
  </body>
</html>""".replace("__OPS_MAINTENANCE_STATE__", json.dumps(maintenance_state or {})).replace("__OPS_MAINTENANCE_POPUP_OPEN__", "true" if maintenance_popup_open else "false")
    response = Response(body, mimetype="text/html")
    response.vary.add("Cookie")
    return response
