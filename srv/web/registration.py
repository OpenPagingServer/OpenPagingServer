"""Self-registration policy and verified account creation."""

import hashlib
import hmac
import json
import logging
import secrets
import time
from threading import Lock

import pymysql
import regex

from srv import plugins
from srv.email_delivery import MAIL_WORKER, enabled, mailbox, public_email_origin, send_messages, verification_message
from srv.email_verification import EMAIL_PENDING
from srv.web import app as web
from srv.web.account_email import TOKEN_PATTERN, account_page, ensure_schema as ensure_email_schema, set_verified_email
from srv.web.login_style import REQUIRED_MARK, login_input_field

SETTING = "identity_self_registration"
LOGIN_RESEND_SESSION_KEY = "registration_login_resend"
DEFAULT_POLICY = {"enabled": False, "permissions": [], "groups": [], "questions": []}
MAX_QUESTIONS = 12
MAX_ANSWERS = 12
MAX_EMAIL_RULES = 12
MAX_EMAIL_RULE_LENGTH = 256
EMAIL_NOT_ALLOWED = "You don't have permission to create an account"
DOMAIN_GLOB = regex.compile(r"[A-Za-z0-9*.-]+")
DOMAIN_LABEL = regex.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
SCOPE_LABELS = {
    "groups": "Restrict Groups",
    "messages": "Restrict Messages",
    "bell_schedules": "Restrict Bell Schedules",
}
SCHEMA_LOCK = Lock()
schema_ready = False
LOGGER = logging.getLogger(__name__)
REQUIRED_CHECKBOX_SCRIPT = """
<script>
for (const fieldset of document.querySelectorAll('[data-registration-required-checkboxes]')) {
    const boxes = Array.from(fieldset.querySelectorAll('input[type="checkbox"]'));
    const first = boxes[0];
    if (!first) continue;
    function validateChoices() {
        first.setCustomValidity(boxes.some(box => box.checked) ? '' : 'Select at least one answer.');
    }
    fieldset.addEventListener('change', validateChoices);
    window.addEventListener('pageshow', validateChoices);
    validateChoices();
}
</script>
"""


REGISTRATION_EMAIL_SCRIPT = """
<script>
(() => {
    const email = document.getElementById('email');
    const suffix = document.getElementById('email-suffix');
    const form = email.form;
    const questions = Array.from(form.querySelectorAll('[data-registration-question]'));
    let lastAddress = null;
    let version = 0;
    let timer;

    function syncQuestions(indices) {
        for (const question of questions) {
            const show = indices.includes(Number(question.dataset.registrationQuestion));
            question.hidden = !show;
            for (const input of question.querySelectorAll('input')) input.disabled = !show;
        }
    }

    function syncEmail(initial = false) {
        const address = email.value.trim();
        const explicitDomain = address.includes('@');
        if (suffix) suffix.hidden = explicitDomain;
        if (!questions.length) return;
        if (address === lastAddress) return;
        lastAddress = address;
        if (initial) return;
        const requestVersion = ++version;
        clearTimeout(timer);
        syncQuestions([]);
        if (!explicitDomain && !suffix) return;
        timer = setTimeout(async () => {
            try {
                const response = await fetch(form.action, {
                    method: 'POST',
                    body: new URLSearchParams({
                        csrf: form.elements.csrf.value,
                        registration_action: 'question_preview',
                        email: address
                    })
                });
                if (!response.ok) return;
                const result = await response.json();
                if (requestVersion === version && result.policy_digest === form.elements.policy_digest.value)
                    syncQuestions(result.questions);
            } catch (_) {}
        }, 250);
    }

    email.addEventListener('input', () => syncEmail());
    email.addEventListener('change', () => syncEmail());
    window.addEventListener('pageshow', () => syncEmail());
    syncEmail(true);
})();
</script>
"""


def policy(config):
    try:
        value = json.loads(config.get(SETTING) or "{}")
    except (TypeError, ValueError):
        return DEFAULT_POLICY
    return {**DEFAULT_POLICY, **value} if isinstance(value, dict) else DEFAULT_POLICY


def domain_name(value):
    if not isinstance(value, str):
        return ""
    try:
        domain = value.strip().encode("idna").decode("ascii").lower()
    except UnicodeError:
        return ""
    if len(domain) > 253 or not all(DOMAIN_LABEL.fullmatch(label) for label in domain.split(".")):
        return ""
    return domain


def _domain_expression(pattern):
    if DOMAIN_GLOB.fullmatch(pattern) and ".*" not in pattern:
        return regex.escape(pattern).replace(r"\*", ".*")
    return pattern


def _question_domain_pattern(pattern):
    for prefix in (".*@", "*@", "@"):
        if pattern.startswith(prefix):
            return pattern[len(prefix):]
    return pattern if "@" not in pattern else None


def _rule_expression(pattern, *, question_rule=False):
    if pattern == "*":
        return ".*"
    local, separator, domain = pattern.rpartition("@")
    if question_rule:
        domain_pattern = _question_domain_pattern(pattern)
        if domain_pattern is not None:
            return _domain_expression(domain_pattern)
        if regex.fullmatch(r"[A-Za-z0-9._%+-]+", local) and domain_name(domain):
            return regex.escape(pattern)
    if separator:
        if local in ("", "*"):
            local = ".+"
        return local + "@" + _domain_expression(domain)
    if "." in pattern and DOMAIN_GLOB.fullmatch(pattern) and ".*" not in pattern:
        return ".+@" + _domain_expression(pattern)
    return pattern


def normalize_rules(value, *, question_rule=False):
    if isinstance(value, str):
        value = value.splitlines()
    if not isinstance(value, list) or not all(isinstance(line, str) for line in value):
        raise ValueError("Enter valid email or domain patterns.")
    patterns = list(dict.fromkeys(line.strip() for line in value if line.strip()))
    if len(patterns) > MAX_EMAIL_RULES or any(len(pattern) > MAX_EMAIL_RULE_LENGTH or not pattern.isprintable()
                                            for pattern in patterns):
        raise ValueError(f"Enter up to {MAX_EMAIL_RULES} patterns of {MAX_EMAIL_RULE_LENGTH} characters each.")
    for pattern in patterns:
        try:
            expression = _rule_expression(pattern, question_rule=question_rule)
            if not expression:
                raise regex.error("Empty pattern")
            regex.compile(expression, regex.IGNORECASE)
        except regex.error:
            raise ValueError(f"Invalid email or domain pattern: {pattern}") from None
    return patterns


def _matches_expression(expression, value):
    try:
        return regex.fullmatch(expression, value, regex.IGNORECASE, timeout=0.025) is not None
    except (regex.error, TimeoutError):
        return False


def _matches_rules(patterns, value):
    if not patterns:
        return True
    return any(_matches_expression(_rule_expression(pattern), value)
               for pattern in patterns if isinstance(pattern, str))


def email_allowed(value, email):
    return _matches_rules(value.get("restricted_emails", []), email)


def default_domain_allowed(patterns, domain):
    if not patterns:
        return True
    for pattern in patterns:
        expression = _rule_expression(pattern)
        local, _, _domain = expression.rpartition("@")
        candidates = [f"registration@{domain}"]
        literal_local = local.removeprefix("^")
        if regex.fullmatch(r"[A-Za-z0-9._%+-]+", literal_local):
            candidates.append(f"{literal_local}@{domain}")
        if any(_matches_expression(expression, candidate) for candidate in candidates):
            return True
        if regex.search(r"\(\?(?:[=!]|<[=!]|P=|\(|R|[0-9&])|\\(?:[1-9]|g[<{]|k[<{])", expression):
            continue
        try:
            match = regex.fullmatch(expression, f"@{domain}", regex.IGNORECASE | regex.REVERSE,
                                    partial=True, timeout=0.025)
            if match and match.partial:
                return True
        except (regex.error, TimeoutError):
            continue
    return False


def registration_address(value, address):
    address = address.strip()
    if address and "@" not in address and value.get("default_domain"):
        address += "@" + value["default_domain"]
    return mailbox(address) if len(address) <= 255 else ""


def registration_domain(value, address):
    if "@" in address:
        return domain_name(address.rsplit("@", 1)[1])
    return value.get("default_domain", "")


def question_applies(question, domain, email):
    patterns = question.get("restricted_domains", [])
    for pattern in patterns:
        if not isinstance(pattern, str):
            continue
        target = email if _question_domain_pattern(pattern) is None else domain
        if target and _matches_expression(_rule_expression(pattern, question_rule=True), target):
            return True
    return not patterns


def question_indices(value, address):
    domain = registration_domain(value, address)
    email = registration_address(value, address)
    return [index for index, question in enumerate(value["questions"]) if question_applies(question, domain, email)]


def account_role(value):
    role = value.get("role", "user" if value.get("permissions") else "receiver")
    return "user" if role == "user" else "receiver"


def availability_error(config):
    if not enabled(config) or not mailbox(config.get("email_from")) or not public_email_origin(config.get("email_origin")):
        return "Configure email delivery and an HTTPS server URL in Email settings to enable registration."
    identity = web.identity_provider_settings(config)
    provider = web.configured_identity_provider(identity)
    if (not web.identity_local_login_allowed(identity)
            or (provider == "ldap" and identity["ldap_local_login_fallback"] != "1")):
        return "Allow local sign-in in Identity settings to enable registration."
    return ""


def available(config):
    return policy(config)["enabled"] is True and not web.demo_mode_active() and not availability_error(config)


def encode_policy(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def ensure_schema():
    global schema_ready
    with SCHEMA_LOCK:
        if schema_ready:
            return
        web.execute("""
            CREATE TABLE IF NOT EXISTS user_registrations (
                token_digest CHAR(64) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
                username VARCHAR(100) NOT NULL,
                email VARCHAR(255) NOT NULL,
                password_hash CHAR(64) DEFAULT NULL,
                salt CHAR(32) DEFAULT NULL,
                group_ids TEXT NOT NULL,
                answer_choices TEXT DEFAULT NULL,
                policy_digest CHAR(64) NOT NULL,
                expires_at DATETIME NOT NULL,
                KEY user_registrations_expiry (expires_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        columns = web.table_columns("user_registrations")
        for name, definition in (("password_hash", "CHAR(64)"), ("salt", "CHAR(32)"), ("answer_choices", "TEXT")):
            if name not in columns:
                try:
                    web.execute(f"ALTER TABLE user_registrations ADD COLUMN {name} {definition} DEFAULT NULL")
                except pymysql.err.OperationalError as exc:
                    if exc.args[0] != 1060:
                        raise
        schema_ready = True


def matching_answers(value, form, email=""):
    matches = []
    for index in question_indices(value, email):
        question = value["questions"][index]
        key = f"answer_{index}"
        kind = question.get("type", "choice")
        submitted = [form.get(key, "")] if kind == "text" else form.getlist(key)
        answers = [answer for answer in submitted if answer.strip()]
        if question.get("required") is True and not answers:
            raise ValueError(f'Answer the required question “{question["label"]}”.')
        if kind == "text":
            answer = answers[0].strip().casefold() if answers else ""
            for number, choice in enumerate(question["answers"]):
                if answer and answer == choice["label"].strip().casefold():
                    matches.append((index, number))
            continue
        choices = {str(number): number for number, _ in enumerate(question["answers"])}
        if (kind != "checkboxes" and len(answers) > 1) or any(answer not in choices for answer in answers):
            raise ValueError("Select from the available answers for each question.")
        matches.extend((index, number) for number in sorted({choices[answer] for answer in answers}))
    return matches


def access_profile(value, matches, email=""):
    applicable = set(question_indices(value, email))
    answers = [value["questions"][question]["answers"][answer] for question, answer in matches if question in applicable]
    profiles = [value, *answers]
    user_profiles = [entry for entry in profiles if account_role(entry) == "user"]
    permissions = {permission for entry in user_profiles for permission in web.permission_token_set(entry.get("permissions"))}
    userperm = web.serialize_permission_tokens(permissions)
    role = "user" if user_profiles else "receiver"
    scopes = {}
    for scope in SCOPE_LABELS:
        selections = [entry.get("scopes", {})[scope] for entry in user_profiles if scope in entry.get("scopes", {})]
        if selections:
            scopes[scope] = sorted({identifier for selected in selections for identifier in selected})
    return {
        "role": role,
        "userperm": (userperm or web.NO_ASSIGNED_USER_PERMISSIONS) if role == "user" else "",
        "groups": sorted({group for entry in profiles for group in entry.get("groups", [])}),
        "plugin_permissions": plugins.normalize_ldap_permission_keys(
            [key for entry in profiles for key in entry.get("plugin_permissions", [])]
        ),
        "scopes": scopes,
    }


def _account_conflicts(username, email):
    return web.query_one("""
        SELECT MAX(username=%s OR email=%s) AS username_in_use,
               MAX(username=%s OR email=%s) AS email_in_use
        FROM users WHERE username IN (%s,%s) OR email IN (%s,%s)
    """, (username, username, email, email, username, email, username, email)) or {}


def _send_confirmation(config, email, username, token):
    try:
        origin = public_email_origin(config.get("email_origin"))
        url = f"{origin}/register/verify?token={token}"
        message = verification_message(config, email, username, url, registration=True)
        send_messages(config, [message])
    except Exception as exc:
        LOGGER.warning("Could not send registration email (%s)", type(exc).__name__)


def _queue_confirmation(config, username, email, token):
    web.session["registration_started"] = _digest(token)
    MAIL_WORKER.submit(_send_confirmation, config, email, username, token)


def _issue_signup_token(user_id, email):
    token = secrets.token_urlsafe(32)
    web.execute("""
        INSERT INTO user_email_actions (user_id, purpose, email, token_digest, expires_at)
        VALUES (%s,'signup',%s,%s,DATE_ADD(NOW(), INTERVAL 30 MINUTE))
        ON DUPLICATE KEY UPDATE email=VALUES(email), token_digest=VALUES(token_digest),
            expires_at=VALUES(expires_at)
    """, (user_id, email, _digest(token)))
    return token


def _can_send_verification(config):
    return (not web.demo_mode_active() and enabled(config) and mailbox(config.get("email_from"))
            and public_email_origin(config.get("email_origin")))


def _resend_signup_token(user):
    if web.check_rate_limit("registration-resend", str(user["id"]), 3, 1800) is None:
        return _issue_signup_token(user["id"], user["email"])
    return None


def _resend_proof(user):
    return _digest(encode_policy([user["email"], user["password"], user["salt"]]))


def login_verification_required(config, user):
    response = {"success": False, "verification_required": True, "message": "Verify your email address before signing in."}
    if _can_send_verification(config) and mailbox(user["email"]):
        nonce = secrets.token_urlsafe(32)
        web.session[LOGIN_RESEND_SESSION_KEY] = {
            "nonce": nonce, "user_id": user["id"], "proof": _resend_proof(user),
            "expires": int(time.time()) + 300,
        }
        response["resend_token"] = nonce
    return web.jsonify(response)


def resend_login_verification(config):
    saved = web.session.get(LOGIN_RESEND_SESSION_KEY, {})
    nonce = web.request.form.get("resend_verification", "")
    expired = "Sign in again to request a new verification email."
    if (not saved or saved["expires"] <= time.time()
            or not hmac.compare_digest(saved["nonce"].encode(), nonce.encode())):
        return web.jsonify(success=False, message=expired), 403
    if not _can_send_verification(config):
        return web.jsonify(success=False, message="Email delivery is unavailable. Contact your administrator."), 503
    web.ensure_identity_access_schema()
    ensure_email_schema()
    with web.identity_transaction():
        user = web.query_one("""
            SELECT id, username, email, password, salt FROM users
            WHERE id=%s AND email_verified=0 AND auth_provider='local' FOR UPDATE
        """, (saved["user_id"],))
        if not user or not mailbox(user["email"]) or not hmac.compare_digest(saved["proof"], _resend_proof(user)):
            web.session.pop(LOGIN_RESEND_SESSION_KEY, None)
            return web.jsonify(success=False, message=expired), 403
        token = _resend_signup_token(user)
        if token is None:
            return web.jsonify(success=False, message="Too many verification requests. Try again later."), 429
    web.session.pop(LOGIN_RESEND_SESSION_KEY, None)
    _queue_confirmation(config, user["username"], user["email"], token)
    return web.jsonify(success=True, message="Check your inbox for a new verification email.")


def _start(config, value, username, email, password, matches):
    web.ensure_identity_access_schema()
    ensure_email_schema()
    profile = access_profile(value, matches, email)
    packages = plugins.user_permission_packages() if profile["plugin_permissions"] else []
    salt = secrets.token_hex(16)
    with web.identity_transaction():
        saved = web.query_one("SELECT value FROM systemsettings WHERE parameter=%s FOR UPDATE", (SETTING,))
        current = {**config, SETTING: (saved or {}).get("value")}
        if (not available(current) or policy(current) != value or not email_allowed(value, email)
                or any(_account_conflicts(username, email).values())):
            return False
        user_id = _create_account(username, email, _digest(password + salt), salt, profile, packages)
        token = _issue_signup_token(user_id, email)
    _queue_confirmation(config, username, email, token)
    return True


def _signup_user(token):
    if not TOKEN_PATTERN.fullmatch(token):
        return None
    web.ensure_identity_access_schema()
    ensure_email_schema()
    return web.query_one("""
        SELECT u.id, u.username FROM users AS u JOIN user_email_actions AS a ON a.user_id=u.id
        WHERE a.token_digest=%s AND a.purpose='signup' AND a.expires_at>NOW()
            AND u.email_verified=0 AND BINARY u.email=BINARY a.email
    """, (_digest(token),))


def _verify_signup(user_id, token, password):
    with web.identity_transaction():
        user = web.query_one(
            "SELECT id, email, email_verified, password, salt FROM users WHERE id=%s FOR UPDATE", (user_id,),
        )
        action = web.query_one("""
            SELECT email FROM user_email_actions
            WHERE user_id=%s AND purpose='signup' AND token_digest=%s AND expires_at>NOW() FOR UPDATE
        """, (user_id, _digest(token)))
        if not user or user["email_verified"] != EMAIL_PENDING or not action or user["email"] != action["email"]:
            return "invalid"
        if not _same_browser(token) and (not 8 <= len(password) <= 1024 or not web.verify_local_password(password, user)):
            return "password"
        set_verified_email(user_id, user["email"], True)
    return "verified"


def _pending(token, *, lock=False):
    if not TOKEN_PATTERN.fullmatch(token):
        return None
    ensure_schema()
    lock_clause = " FOR UPDATE" if lock else ""
    return web.query_one("""
        SELECT username, email, password_hash, salt, group_ids, answer_choices, policy_digest FROM user_registrations
        WHERE token_digest=%s AND expires_at>NOW()
    """ + lock_clause, (_digest(token),))


def _same_browser(token):
    return hmac.compare_digest(web.session.get("registration_started", ""), _digest(token))


def _finish_legacy(config, token, password):
    ensure_schema()
    ensure_email_schema()
    web.ensure_identity_access_schema()
    initial_policy = policy(config)
    possible_profiles = [initial_policy, *(answer for question in initial_policy["questions"] for answer in question["answers"])]
    packages = plugins.user_permission_packages() if any(profile.get("plugin_permissions") for profile in possible_profiles) else []
    with web.identity_transaction():
        stored = web.query_one("SELECT value FROM systemsettings WHERE parameter=%s FOR UPDATE", (SETTING,))
        current = {**config, SETTING: (stored or {}).get("value")}
        value = policy(current)
        pending = _pending(token, lock=True)
        if not available(current) or not pending or pending["policy_digest"] != _digest(encode_policy(value)):
            return False
        username, email = pending["username"], pending["email"]
        if not email_allowed(value, email) or any(_account_conflicts(username, email).values()):
            return False
        salt = pending["salt"]
        password_hash = pending["password_hash"]
        if not password_hash:
            salt = secrets.token_hex(16)
            password_hash = _digest(password + salt)
        elif not _same_browser(token) and not hmac.compare_digest(password_hash, _digest(password + salt)):
            return False
        choices = pending["answer_choices"]
        profile = access_profile(value, json.loads(choices) if choices is not None else [], email)
        if choices is None:
            profile["groups"] = json.loads(pending["group_ids"])
        user_id = _create_account(username, email, password_hash, salt, profile, packages)
        set_verified_email(user_id, email, True)
        web.execute("DELETE FROM user_registrations WHERE token_digest=%s", (_digest(token),))
    return True


def _create_account(username, email, password_hash, salt, profile, packages):
    scopes = profile["scopes"]
    user_id = web.execute("""
        INSERT INTO users (username, email, password, salt, role, auth_provider, userperm,
            restrict_groups, restrict_messages, restrict_bell_schedules, self_registered, email_verified)
        VALUES (%s,%s,%s,%s,%s,'local',%s,%s,%s,%s,1,0)
    """, (username, email, password_hash, salt, profile["role"], profile["userperm"],
          "groups" in scopes, "messages" in scopes, "bell_schedules" in scopes))
    for scope, assign in (
        ("groups", web.set_user_group_access_ids),
        ("messages", web.set_user_message_access_ids),
        ("bell_schedules", web.set_user_bell_schedule_access_ids),
    ):
        if scopes.get(scope):
            assign(user_id, scopes[scope])
    if packages and profile["plugin_permissions"]:
        selected = set(profile["plugin_permissions"])
        changes = [
            change for change in plugins.user_permission_changes(
                packages, {key.rsplit("/", 1)[0] for key in selected}, selected,
            ) if change[3]
        ]
        if changes:
            plugins.save_user_permission_changes(user_id, changes)
    if profile["groups"]:
        web.sync_identity_recipient_groups(user_id, profile["groups"])
    return user_id


def _form(title, config, csrf, fields, button, error=""):
    notice = f'<p class="error" role="alert">{web.h(error)}</p>' if error else ""
    return account_page(config, title, f"""{notice}<form method="post" action="{web.h(web.request.path)}">
        <input type="hidden" name="csrf" value="{web.h(csrf)}">
        {fields}<button type="submit">{button}</button>
    </form>""", login_layout=True)


RESEND_LINK = '<p><a href="/register/verify?resend=1">Resend verification email</a></p>'


def _text_field(name, label, attributes, *, error="", required_marker=False, suffix="", suffix_hidden=False):
    return login_input_field(name, label, attributes, name=name, error=error, required_marker=required_marker,
                             suffix=suffix, suffix_hidden=suffix_hidden)


def _password_fields(*, confirm=True):
    autocomplete = "new-password" if confirm else "current-password"
    attributes = f'type="password" required minlength="8" maxlength="1024" autocomplete="{autocomplete}"'
    password = _text_field("password", "Password", attributes)
    if confirm:
        password += _text_field("confirm_password", "Confirm password", attributes)
    return password


def _question_field(index, question, form, *, visible=True):
    key = f"answer_{index}"
    label = web.h(question["label"])
    kind = question.get("type", "choice")
    required = question.get("required") is True
    disabled = "" if visible else " disabled"
    if kind == "text":
        answer = web.h(form.get(key, "")[:160])
        attributes = f'value="{answer}" maxlength="160"{" required" if required else ""}{disabled}'
        return _text_field(key, question["label"], attributes, required_marker=required)
    input_type = "checkbox" if kind == "checkboxes" else "radio"
    selected = set(form.getlist(key)) if input_type == "checkbox" else {form.get(key, "")}
    native_required = " required" if required and input_type == "radio" else ""
    options = "".join(
        f'<label><input type="{input_type}" name="{key}" value="{number}"{native_required}{disabled}'
        f'{" checked" if str(number) in selected else ""}>'
        f'<span class="registration-choice-mark" aria-hidden="true"></span><span>{web.h(answer["label"])}</span></label>'
        for number, answer in enumerate(question["answers"])
    )
    marker = REQUIRED_MARK if required else ""
    group = ""
    if required and input_type == "checkbox":
        group = " data-registration-required-checkboxes"
        marker += '<span class="registration-visually-hidden"> (required)</span>'
    return f'<fieldset class="registration-choices"{group}><legend>{label}{marker}</legend>{options}</fieldset>'


def _registration(config, csrf):
    value = policy(config)
    policy_digest = _digest(encode_policy(value))
    form = web.request.form
    username = form.get("username", "").strip()
    address = form.get("email", "").strip()
    error = ""
    email_error = ""
    conflicts = {}
    if web.request.method == "POST":
        email = registration_address(value, address)
        if not email:
            email_error = "Enter a valid email address."
        elif not email_allowed(value, email):
            email_error = EMAIL_NOT_ALLOWED
        password = form.get("password", "")
        if not 1 <= len(username) <= 100 or not username.isprintable() or "@" in username:
            error = "Enter a username of up to 100 characters without an @ sign."
        elif email_error:
            pass
        elif not 8 <= len(password) <= 1024 or password != form.get("confirm_password"):
            error = "Enter matching passwords of at least 8 characters."
        elif form.get("policy_digest") != policy_digest:
            form = web.request.form.copy()
            for key in tuple(form):
                if key.startswith("answer_"):
                    del form[key]
            error = "Registration questions changed. Review the form and submit it again."
        else:
            try:
                matches = matching_answers(value, form, email)
            except ValueError as exc:
                error = str(exc)
            else:
                conflicts = _account_conflicts(username, email)
                if not any(conflicts.values()):
                    limited = web.check_rate_limit("registration-email", email.casefold(), 3, 1800)
                    if limited is not None:
                        return limited
                    try:
                        created = _start(config, value, username, email, password, matches)
                    except pymysql.err.IntegrityError as exc:
                        if exc.args[0] != 1062:
                            raise
                        created = False
                    if created:
                        return account_page(
                            config, "Check your email",
                            "<p>Your account was created. Verify your email before signing in.</p>" + RESEND_LINK,
                            login_layout=True,
                        )
                    conflicts = _account_conflicts(username, email)
                    if not any(conflicts.values()):
                        error = "Registration settings changed. Reload the page and try again."
    fields = f'<input type="hidden" name="policy_digest" value="{policy_digest}">'
    fields += _text_field(
        "username", "Username", f'value="{web.h(username[:100])}" autocomplete="username" required maxlength="100"',
        error="This username is already in use." if conflicts.get("username_in_use") else "",
    )
    default_domain = value.get("default_domain", "")
    email_type = 'type="text" inputmode="email"' if default_domain else 'type="email"'
    fields += _text_field(
        "email", "Email address", f'value="{web.h(address[:255])}" {email_type} autocomplete="email" required maxlength="255"',
        error=email_error or ("This email address is already in use." if conflicts.get("email_in_use") else ""),
        suffix=f"@{default_domain}" if default_domain else "", suffix_hidden="@" in address,
    )
    fields += _password_fields()
    active_questions = set(question_indices(value, address))
    for index, question in enumerate(value["questions"]):
        visible = index in active_questions
        field = _question_field(index, question, form, visible=visible)
        if question.get("restricted_domains"):
            field = f'<div data-registration-question="{index}"{" hidden" if not visible else ""}>{field}</div>'
        fields += field
    if default_domain or any(question.get("restricted_domains") for question in value["questions"]):
        fields += REGISTRATION_EMAIL_SCRIPT
    if any(question.get("type") == "checkboxes" and question.get("required") is True for question in value["questions"]):
        fields += REQUIRED_CHECKBOX_SCRIPT
    return _form("Register", config, csrf, fields, "CREATE ACCOUNT", error)


def _resend(config, csrf):
    title = "Resend verification email"
    if not _can_send_verification(config):
        return account_page(config, title, "<p>Email delivery is unavailable. Contact your administrator.</p>", login_layout=True)
    if web.request.method == "POST":
        name = web.request.form.get("username", "").strip()
        password = web.request.form.get("password", "")
        if 1 <= len(name) <= 255 and 8 <= len(password) <= 1024:
            web.ensure_identity_access_schema()
            ensure_email_schema()
            confirmation = None
            with web.identity_transaction():
                user = web.query_one("""
                    SELECT id, username, email, password, salt FROM users
                    WHERE self_registered=1 AND email_verified=0 AND auth_provider='local'
                        AND (username=%s OR email=%s) LIMIT 1 FOR UPDATE
                """, (name, name))
                if user and mailbox(user["email"]) and web.verify_local_password(password, user):
                    token = _resend_signup_token(user)
                    if token:
                        confirmation = (user["username"], user["email"], token)
            if confirmation:
                _queue_confirmation(config, *confirmation)
        return account_page(config, "Check your email",
                            "<p>If the account is awaiting verification and the credentials match, you’ll receive a new link.</p>",
                            login_layout=True)
    fields = _text_field("username", "Username or email address", 'required maxlength="255" autocomplete="username"')
    fields += _password_fields(confirm=False)
    return _form(title, config, csrf, fields, "Resend verification email")


def _verification(config, csrf):
    token = web.request.values.get("token", "")
    if not token:
        return _resend(config, csrf)
    invalid = "<p>This link is invalid or has expired.</p>" + RESEND_LINK
    signup = _signup_user(token)
    if signup:
        title = "Verify your email address"
        password_required = not _same_browser(token)
        error = ""
        if web.request.method == "POST":
            password = web.request.form.get("password", "")
            result = _verify_signup(signup["id"], token, password)
            if result == "verified":
                if _same_browser(token):
                    web.session.pop("registration_started", None)
                return account_page(config, "Email verified",
                                    '<p>You can now <a href="/login?local=1">sign in to your account</a>.</p>',
                                    login_layout=True)
            if result == "invalid":
                return account_page(config, title, invalid, login_layout=True)
            error = "Enter the password you chose when you registered."
        fields = f'<input type="hidden" name="token" value="{web.h(token)}">'
        username = web.h(signup["username"])
        if password_required:
            fields += f"<p>Enter the password for <strong>{username}</strong> to verify your email.</p>"
            fields += _password_fields(confirm=False)
        else:
            fields += f"<p>Confirm the email address for <strong>{username}</strong>.</p>"
        return _form(title, config, csrf, fields, "Verify email", error)

    title = "Finish creating your account"
    invalid += '<p><a href="/register">Start registration again</a></p>' if available(config) else ""
    pending = _pending(token) if available(config) else None
    if not pending or pending["policy_digest"] != _digest(encode_policy(policy(config))):
        return account_page(config, title, invalid, login_layout=True)
    legacy = not pending["password_hash"]
    password_required = legacy or not _same_browser(token)
    error = ""
    if web.request.method == "POST":
        password = web.request.form.get("password", "")
        if legacy and (not 8 <= len(password) <= 1024 or password != web.request.form.get("confirm_password")):
            error = "Enter matching passwords of at least 8 characters."
        elif password_required and not legacy and (
            not 8 <= len(password) <= 1024
            or not hmac.compare_digest(pending["password_hash"], _digest(password + pending["salt"]))
        ):
            error = "Enter the password you chose when you registered."
        else:
            try:
                created = _finish_legacy(config, token, password)
            except pymysql.err.IntegrityError as exc:
                if exc.args[0] != 1062:
                    raise
                created = False
            if not created:
                return account_page(config, title, invalid, login_layout=True)
            if _same_browser(token):
                web.session.pop("registration_started", None)
            return account_page(config, "Account created",
                                '<p>Your email is verified. <a href="/login?local=1">Sign in to your account</a>.</p>',
                                login_layout=True)
    username = web.h(pending["username"])
    fields = f'<input type="hidden" name="token" value="{web.h(token)}">'
    if legacy:
        fields += f"<p>Create a password for <strong>{username}</strong>.</p>"
    elif password_required:
        fields += f"<p>Enter the password you chose for <strong>{username}</strong>.</p>"
    else:
        fields += f"<p>Confirm your email address to create the account <strong>{username}</strong>.</p>"
    if password_required:
        fields += _password_fields(confirm=legacy)
    return _form(title, config, csrf, fields, "Verify email and create account", error)


def handle_request(*, verify):
    config = web.settings()
    if web.demo_mode_active() or (not verify and not available(config)):
        web.abort(404)
    csrf = web.session.setdefault("registration_csrf", secrets.token_urlsafe(32))
    if web.request.method == "POST":
        if not hmac.compare_digest(csrf.encode(), web.request.form.get("csrf", "").encode()):
            web.abort(403)
        if not verify and web.request.form.get("registration_action") == "question_preview":
            limited = web.check_rate_limit("registration-question-preview", web.client_ip(), 60, 60)
            if limited is not None:
                return limited
            value = policy(config)
            address = web.request.form.get("email", "").strip()
            return web.jsonify(questions=question_indices(value, address), policy_digest=_digest(encode_policy(value)))
        limited = web.check_rate_limit("registration-verify" if verify else "registration", web.client_ip(), 10, 900)
        if limited is not None:
            return limited
    return _verification(config, csrf) if verify else _registration(config, csrf)
