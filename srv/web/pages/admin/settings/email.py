import hmac
import secrets
from srv.email_delivery import broadcasts_allowed, enabled, mailbox, public_email_origin
from srv.web.account_email import email_is_verified
from srv.web.app import (
    abort, demo_mode_active, demo_mode_enabled, execute_many, h, legacy_user_context, redirect,
    request, require_admin, session, settings,
)
from srv.web.pages.admin.settings.common import settings_page


def handle_request():
    user = require_admin()
    if not isinstance(user, dict):
        return user
    locked = demo_mode_active()
    data = settings()
    csrf = session.setdefault("email_settings_csrf", secrets.token_urlsafe(32))
    error = ""
    if request.method == "POST":
        if locked or not hmac.compare_digest(csrf.encode(), request.form.get("csrf", "").encode()):
            abort(403)
        form = request.form
        transport = form.get("transport", "").strip()
        values = {"email_transport": transport}
        if enabled(values):
            values["email_from"] = form.get("from", "").strip()
            values["email_origin"] = form.get("origin", "").strip().rstrip("/")
            values.update({f"email_{key}": "1" if key in form else "0"
                           for key in ("broadcasts", "verification_required", "password_reset")})
            values["email_verification"] = values["email_verification_required"]
        if transport == "smtp":
            values.update({f"email_{key}": form.get(key, "").strip()
                           for key in ("host", "port", "security", "username")})
            if form.get("password"):
                values["email_password"] = form["password"]
        host = values.get("email_host", "")
        port = values.get("email_port", "")
        origin = values.get("email_origin", "")
        valid_origin = public_email_origin(origin)
        if transport not in {"off", "postfix", "smtp"}:
            error = "Select an email transport."
        elif enabled(values) and not mailbox(values["email_from"]):
            error = "Enter a valid From email address."
        elif transport == "smtp" and (
            not host or any(char.isspace() for char in host) or "/" in host
            or not port.isascii() or not port.isdecimal() or len(port) > 5 or not 0 < int(port) <= 65535
            or values["email_security"] not in {"starttls", "tls"}
        ):
            error = "Enter an SMTP hostname, a port from 1 to 65535, and a TLS mode."
        elif enabled(values) and not valid_origin:
            error = "Enter the public HTTPS address of this server for email links."
        elif values.get("email_verification") == "1" and not email_is_verified(user["id"], user.get("email")):
            error = "Verify your own address in Manage Users before requiring email verification."
        if not error:
            execute_many([
                ("""INSERT INTO systemsettings (parameter, value, description) VALUES (%s, %s, %s)
                    ON DUPLICATE KEY UPDATE value=VALUES(value), description=VALUES(description)""",
                 (key, value, key.replace("_", " ").capitalize()))
                for key, value in values.items()
            ])
            return redirect("/admin/settings/email?saved=1", code=303)
        data.update(values)

    def field(key, label, kind="text", default="", attributes=""):
        value = h(data.get(f"email_{key}", default))
        return f'<label class="info-row email-field"><span class="info-label">{label}</span><input name="{key}" type="{kind}" value="{value}" {attributes}></label>'

    def select(key, label, options):
        current = data.get(f"email_{key}", options[0][0])
        choices = "".join(f'<option value="{value}"{" selected" if value == current else ""}>{name}</option>'
                          for value, name in options)
        return f'<label class="info-row email-field"><span class="info-label">{label}</span><select name="{key}">{choices}</select></label>'

    def checkbox(key, label):
        selected = broadcasts_allowed(data) if key == "broadcasts" else data.get(f"email_{key}") == "1"
        checked = " checked" if selected else ""
        return f"""
          <label class="info-row email-toggle">
            <span class="info-label">{label}</span>
            <span class="switch"><input type="checkbox" name="{key}"{checked}><span class="slider"></span></span>
          </label>"""

    status = error or ("Email settings saved." if request.args.get("saved") == "1" else "")
    mail_hidden = "" if enabled(data) else " hidden disabled"
    remote_hidden = "" if data.get("email_transport") == "smtp" else " hidden disabled"
    postfix_hidden = "" if data.get("email_transport") == "postfix" else " hidden"
    body = f"""
      <form method="post" class="login-settings email-settings">
        <input type="hidden" name="csrf" value="{h(csrf)}">
        <fieldset{" disabled" if locked else ""}>
          <div class="info-card">
          <h2>SMTP delivery</h2>
          {select("transport", "Transport", (("off", "Disabled"), ("postfix", "Postfix"), ("smtp", "SMTP")))}
          <p id="email-postfix-note"{postfix_hidden}>The local postfix daemon on this server will be used</p>
          <fieldset id="email-sender"{mail_hidden}>
          {field("from", "From email address", "email")}
          </fieldset>
          <fieldset id="email-remote-options"{remote_hidden}>
          {field("host", "Remote SMTP hostname")}
          {field("port", "Remote SMTP port", "number", "587", 'min="1" max="65535"')}
          {select("security", "Remote connection security", (("starttls", "STARTTLS"), ("tls", "Implicit TLS")))}
          {field("username", "SMTP username", attributes='autocomplete="off"')}
          <label class="info-row email-field"><span class="info-label">SMTP password</span>
            <input type="password" name="password" autocomplete="new-password"
                   placeholder="Enter new password or leave blank to keep same password">
          </label>
          </fieldset>
          </div>
          <fieldset id="email-features"{mail_hidden}>
          <div class="info-card">
          <h2>Email features</h2>
          {checkbox("broadcasts", "Allow sending broadcasts via email")}
          {checkbox("verification_required", "Enable and require email verification")}
          {checkbox("password_reset", "Allow local users with verified email addresses to reset forgotten passwords")}
          {field("origin", "Public HTTPS URL of this server", "url", attributes='placeholder="https://paging.example.com" required')}
          </div>
          </fieldset>
        </fieldset>
        <button type="submit"{" disabled" if locked and not demo_mode_enabled() else ""}>Save Settings</button>
        <span class="save-status" role="status">{h(status)}</span>
      </form>"""
    script = """
    const transport = document.querySelector('.email-settings select[name="transport"]');
    function updateEmailTransport() {
      const enabled = transport.value === 'smtp' || transport.value === 'postfix';
      const fieldsets = {
        'email-sender': enabled,
        'email-features': enabled,
        'email-remote-options': transport.value === 'smtp',
      };
      for (const [id, visible] of Object.entries(fieldsets)) {
        const fieldset = document.getElementById(id);
        fieldset.hidden = fieldset.disabled = !visible;
      }
      document.getElementById('email-postfix-note').hidden = transport.value !== 'postfix';
    }
    transport.addEventListener('change', updateEmailTransport);
    updateEmailTransport();
    """
    return settings_page("Email", legacy_user_context(user), "email", body, script)
