"""Verification and password recovery for registered email addresses."""

import hashlib
import hmac
import logging
import re
import secrets
from threading import Lock

from srv.email_delivery import (
    MAIL_WORKER, enabled, mailbox, new_message, queue_account_security_email, send_messages, verification_message,
)
from srv.email_verification import EMAIL_VERIFIED
from srv.web import app as web
from srv.web.login_style import LOGIN_LOGO_SCRIPT, login_background_css, login_banner_markup, login_logo_markup, login_stylesheet_url

LOGGER = logging.getLogger(__name__)
FEATURES = {"verify": "verification", "reset": "password_reset"}
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
SCHEMA_LOCK = Lock()
schema_ready = False


def available(settings, purpose):
    return (not web.demo_mode_active() and enabled(settings) and bool(settings.get("email_origin"))
            and settings.get("email_" + FEATURES[purpose]) == "1")


def verification_enforced(settings):
    return settings.get("email_verification_required") == "1" and available(settings, "verify")


def ensure_schema():
    global schema_ready
    with SCHEMA_LOCK:
        if schema_ready:
            return
        web.execute("""
            CREATE TABLE IF NOT EXISTS user_email_actions (
                user_id INT NOT NULL,
                purpose VARCHAR(8) NOT NULL,
                email VARCHAR(255) NOT NULL,
                token_digest CHAR(64) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL,
                password_snapshot CHAR(64) DEFAULT NULL,
                expires_at DATETIME DEFAULT NULL,
                verified_at DATETIME DEFAULT NULL,
                PRIMARY KEY (user_id, purpose),
                UNIQUE KEY user_email_action_token (token_digest)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        schema_ready = True


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _password_snapshot(user):
    return _digest(user["password"] + ":" + user["salt"])


def _eligible(user):
    return user and not web.user_account_is_expired(user) and mailbox(user["email"])


def _account_query():
    return """
        SELECT id, username, email, email_verified, auth_provider, password, salt, accountexpire, ldap_account_disabled FROM users
    """


def _verified(user_id, email):
    return web.query_one("""
        SELECT 1 FROM users WHERE id=%s AND BINARY email=%s AND email_verified=%s
    """, (user_id, email, EMAIL_VERIFIED))


def email_is_verified(user_id, email):
    if not mailbox(email):
        return False
    web.ensure_identity_access_schema()
    return bool(_verified(user_id, email))


def set_verified_email(user_id, email, verified):
    if verified:
        web.execute("UPDATE users SET email_verified=%s WHERE id=%s AND BINARY email=%s",
                    (EMAIL_VERIFIED, user_id, email))
        web.execute("""
            INSERT INTO user_email_actions (user_id, purpose, email, verified_at)
            VALUES (%s,'verify',%s,NOW())
            ON DUPLICATE KEY UPDATE email=VALUES(email), verified_at=VALUES(verified_at),
                token_digest=NULL, password_snapshot=NULL, expires_at=NULL
        """, (user_id, email))
        web.execute("DELETE FROM user_email_actions WHERE user_id=%s AND purpose IN ('reset','signup')", (user_id,))
    else:
        web.execute("""
            UPDATE users SET email_verified=CASE WHEN email_verified=0 OR self_registered=1 THEN 0 ELSE 1 END
            WHERE id=%s
        """, (user_id,))
        web.execute("DELETE FROM user_email_actions WHERE user_id=%s", (user_id,))


def _issue(config, purpose, lookup):
    try:
        web.ensure_identity_access_schema()
        ensure_schema()
        by_id = purpose == "verify"
        field = "id" if by_id else "username"
        user = web.query_one(_account_query() + f" WHERE {field}=%s LIMIT 1", (lookup,))
        if not _eligible(user):
            return
        if purpose == "reset" and (user["auth_provider"] != "local" or user["email_verified"] != EMAIL_VERIFIED):
            return
        if purpose == "verify" and user["email_verified"] == EMAIL_VERIFIED:
            return

        token = secrets.token_urlsafe(32)
        web.execute("""
            INSERT INTO user_email_actions (user_id, purpose, email, token_digest, password_snapshot, expires_at)
            VALUES (%s,%s,%s,%s,%s,DATE_ADD(NOW(), INTERVAL 30 MINUTE))
            ON DUPLICATE KEY UPDATE verified_at=IF(BINARY email=VALUES(email), verified_at, NULL),
                email=VALUES(email), token_digest=VALUES(token_digest),
                password_snapshot=VALUES(password_snapshot), expires_at=VALUES(expires_at)
        """, (user["id"], purpose, user["email"], _digest(token),
              _password_snapshot(user) if purpose == "reset" else None))
        url = f"{config['email_origin']}/account/email/{purpose}?token={token}"
        address = mailbox(user["email"])
        if by_id:
            message = verification_message(config, address, user["username"], url)
        else:
            product = config.get("product_name") or "Open Paging Server"
            message = new_message(
                config, address, f"Reset your password on {product}",
                f"Reset your password using this link:\n\n{url}\n\nThis link expires in 30 minutes.",
                content=lambda _image: f'<p><a href="{web.h(url)}">Reset your password</a></p>'
                                        '<p>This link expires in 30 minutes.</p>',
            )
        send_messages(config, [message])
    except Exception as exc:
        LOGGER.warning("Could not send account email (%s)", type(exc).__name__)


def settings_panel(user, config):
    if not available(config, "verify") or not mailbox(user.get("email")):
        return ""
    if email_is_verified(user["id"], user["email"]):
        control = "<p>Email address verified.</p>"
    else:
        csrf = web.session.setdefault("account_email_csrf", secrets.token_urlsafe(32))
        control = f"""
          <form method="post" action="/account/email/send-verification">
            <input type="hidden" name="csrf" value="{web.h(csrf)}">
            <button class="btn-primary" type="submit">Send verification email</button>
          </form>"""
    return f'<div class="general-row"><h3>Email</h3><p>{web.h(user["email"])}</p>{control}</div>'


def _check_csrf():
    expected = web.session.get("account_email_csrf", "")
    if not expected or not hmac.compare_digest(expected.encode(), web.request.form.get("csrf", "").encode()):
        web.abort(403)


def send_verification():
    user = web.require_user()
    if not isinstance(user, dict):
        return user
    config = web.settings()
    if not available(config, "verify"):
        web.abort(404)
    _check_csrf()
    limited = web.check_rate_limit("verify-email", str(user["id"]), 3, 1800)
    if limited is not None:
        return limited
    MAIL_WORKER.submit(_issue, config, "verify", user["id"])
    if verification_enforced(config):
        return web.redirect("/account/email/required?sent=1", code=303)
    web.session["user_settings_flash"] = "If your address needs verification, you’ll receive an email shortly."
    return web.redirect("/user/settings", code=303)


def verification_required():
    user = web.current_user()
    if not user:
        return web.redirect("/login")
    config = web.settings()
    if not verification_enforced(config) or email_is_verified(user["id"], user.get("email")):
        return web.redirect("/login")
    panel = settings_panel(user, config) or "<p>Contact your administrator to add an email address to your account.</p>"
    notice = "<p>If your address needs verification, you’ll receive an email shortly.</p>" if web.request.args.get("sent") == "1" else ""
    return account_page(config, "Verify your email address", f'{notice}{panel}<p><a href="/logout">Log out</a></p>')


def _consume(purpose, token, password):
    web.ensure_identity_access_schema()
    ensure_schema()
    digest = _digest(token)
    conn = web.db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id FROM user_email_actions WHERE token_digest=%s AND purpose=%s", (digest, purpose))
            action = cur.fetchone()
            if not action:
                return False
            user_id = action["user_id"]
            cur.execute(_account_query() + " WHERE id=%s FOR UPDATE", (user_id,))
            user = cur.fetchone()
            cur.execute("""
                SELECT email, password_snapshot FROM user_email_actions
                WHERE user_id=%s AND purpose=%s AND token_digest=%s AND expires_at>NOW() FOR UPDATE
            """, (user_id, purpose, digest))
            action = cur.fetchone()
            if not _eligible(user) or not action or user["email"] != action["email"]:
                return False
            if purpose == "reset":
                if (user["auth_provider"] != "local" or user["email_verified"] != EMAIL_VERIFIED
                        or _password_snapshot(user) != action["password_snapshot"]):
                    return False
                salt = secrets.token_hex(16)
                cur.execute("UPDATE users SET password=%s, salt=%s, password_changed_at=NOW(), require_password_change=0 WHERE id=%s",
                            (_digest(password + salt), salt, user_id))
                cur.execute("UPDATE user_sessions SET revoked_at=NOW() WHERE user_id=%s AND revoked_at IS NULL",
                            (user_id,))
            else:
                cur.execute("UPDATE users SET email_verified=%s WHERE id=%s", (EMAIL_VERIFIED, user_id))
                cur.execute("DELETE FROM user_email_actions WHERE user_id=%s AND purpose IN ('reset','signup')", (user_id,))
            cur.execute("""
                UPDATE user_email_actions SET token_digest=NULL, expires_at=NULL, password_snapshot=NULL,
                    verified_at=CASE WHEN purpose='verify' THEN NOW() ELSE NULL END
                WHERE user_id=%s AND purpose=%s
            """, (user_id, purpose))
        conn.commit()
        if purpose == "reset":
            queue_account_security_email(user, "password_changed")
        return True
    finally:
        conn.close()


def account_page(config, title, content, *, login_layout=False):
    product = config.get("product_name") or "Open Paging Server"
    accent, hover, text = web.ACCENT_COLORS[web.accent_color_key(web.request.cookies.get(web.ACCENT_COLOR_COOKIE))]
    background = login_background_css(config)
    logo = login_logo_markup(config, product)
    favicon = config.get("favicon")
    favicon_html = f'<link rel="icon" href="{web.h(favicon)}">' if favicon else ""
    body_class = "account-email-page registration-page" if login_layout else "account-email-page"
    banner = login_banner_markup(config) if login_layout else ""
    logo_script = f"<script>{LOGIN_LOGO_SCRIPT}</script>" if login_layout else ""
    response = web.Response(f"""<!doctype html>
<html lang="en" class="{'no-wallpaper' if background == 'none' else ''}" style="--ops-accent:{accent};--ops-accent-hover:{hover};--ops-on-accent:{text};--ops-login-background:{background}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{web.h(title)} - {web.h(product)}</title>
  {favicon_html}
  <link rel="stylesheet" href="{web.h(login_stylesheet_url())}">
</head>
<body class="{body_class}">
  {logo if login_layout else ""}
  <main class="center-container">
    {banner if login_layout else logo}
    <div class="login-box">
      <h2>{web.h(title)}</h2>
      {content}
      <a class="text-action" href="/login">Return to login</a>
    </div>
  </main>
  {logo_script}
</body>
</html>""", mimetype="text/html")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def account_email(purpose):
    config = web.settings()
    if purpose not in FEATURES or not available(config, purpose):
        web.abort(404)
    reset = purpose == "reset"
    title = "Reset your password" if reset else "Verify your email address"
    csrf = web.session.setdefault("account_email_csrf", secrets.token_urlsafe(32))
    token = web.request.values.get("token", "")
    error = ""
    if web.request.method == "POST":
        _check_csrf()
        limited = web.check_rate_limit("account-email-" + purpose, web.client_ip(), 10, 900)
        if limited is not None:
            return limited
        if reset and not token and not web.request.form.get("confirm_token"):
            username = web.request.form.get("username", "").strip()
            if username and len(username) <= 100:
                account_limit = web.check_rate_limit("reset-account", username.casefold(), 3, 1800)
                if account_limit is None:
                    MAIL_WORKER.submit(_issue, config, "reset", username)
            return account_page(config, title, "<p>If the account is eligible, you’ll receive a password reset email shortly.</p>")
        password = web.request.form.get("password", "")
        if not TOKEN_PATTERN.fullmatch(token):
            return account_page(config, title, "<p>This link is invalid or has expired.</p>")
        if reset and (not 8 <= len(password) <= 1024 or password != web.request.form.get("confirm_password")):
            error = '<p class="error" role="alert">Enter matching passwords of at least 8 characters.</p>'
        elif _consume(purpose, token, password):
            success = "Your password has been reset." if reset else "Your email address has been verified."
            return account_page(config, title, f"<p>{success}</p>")
        else:
            return account_page(config, title, "<p>This link is invalid or has expired.</p>")

    if token or not reset:
        if not TOKEN_PATTERN.fullmatch(token):
            return account_page(config, title, "<p>This link is invalid or has expired.</p>")
        fields = f'<input type="hidden" name="token" value="{web.h(token)}"><input type="hidden" name="confirm_token" value="1">'
        if reset:
            fields += """<div class="input-field">
<label for="password">New password</label>
<input id="password" name="password" type="password" required minlength="8" maxlength="1024" autocomplete="new-password">
</div><div class="input-field">
<label for="confirm">Confirm new password</label>
<input id="confirm" name="confirm_password" type="password" required minlength="8" maxlength="1024" autocomplete="new-password">
</div>"""
        button = "Reset password" if reset else "Verify email address"
    else:
        fields = '<div class="input-field"><label for="username">Username</label><input id="username" name="username" required maxlength="100" autocomplete="username"></div>'
        button = "Send reset email"
    return account_page(config, title, f"""{error}<form method="post" action="/account/email/{purpose}">
<input type="hidden" name="csrf" value="{web.h(csrf)}">{fields}<button>{button}</button></form>""")
