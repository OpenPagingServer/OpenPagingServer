"""WebAuthn ceremonies for local accounts."""

import base64
import hashlib
import hmac
import json
import secrets
from urllib.parse import urlsplit

from flask import jsonify, request, session
from pymysql import IntegrityError

from srv.email_delivery import queue_account_security_email
from srv.web import app as web

try:
    from webauthn import (
        generate_authentication_options,
        generate_registration_options,
        options_to_json,
        verify_authentication_response,
        verify_registration_response,
    )
    from webauthn.helpers import (
        base64url_to_bytes,
        bytes_to_base64url,
        parse_authentication_credential_json,
        parse_client_data_json,
        parse_registration_credential_json,
    )
    from webauthn.helpers.exceptions import WebAuthnException
    from webauthn.helpers.structs import (
        AuthenticatorSelectionCriteria,
        PublicKeyCredentialDescriptor,
        ResidentKeyRequirement,
        UserVerificationRequirement,
    )
except ImportError as exc:
    AVAILABLE = False
    web.app.logger.warning("Passkeys are unavailable because WebAuthn could not be imported: %s", exc)
else:
    AVAILABLE = True


class PasskeyError(Exception):
    pass


def local_account(user):
    return bool(user) and str(user.get("auth_provider") or "local").strip().lower() == "local"


def webauthn_site():
    scheme = request.scheme
    forwarded = (request.headers.get("X-Forwarded-Proto", ""), request.headers.get("X-Ops-Forwarded-Proto", ""))
    if any(value.split(",", 1)[0].strip().lower() == "https" for value in forwarded):
        scheme = "https"
    host = urlsplit(f"{scheme}://{request.host}")
    rp_id = host.hostname or ""
    if not rp_id or (scheme != "https" and rp_id != "localhost" and not rp_id.endswith(".localhost")):
        raise PasskeyError("Passkeys require HTTPS or localhost.")
    authority = f"[{rp_id}]" if ":" in rp_id else rp_id
    if host.port is not None and host.port != (443 if scheme == "https" else 80):
        authority = f"{authority}:{host.port}"
    return rp_id, f"{scheme}://{authority}"


def _relying_party():
    rp_id, origin = webauthn_site()
    if request.headers.get("Origin") != origin or request.headers.get("Sec-Fetch-Site") == "cross-site":
        raise PasskeyError("Start the passkey flow from this site's sign-in or settings page.")
    return rp_id, origin


def local_passkey_login_allowed(data):
    config = web.identity_provider_settings(data)
    provider = web.configured_identity_provider(config)
    if provider == "ldap":
        return config["ldap_local_login_fallback"] == "1"
    if provider in web.REDIRECT_IDENTITY_PROVIDER_VALUES:
        return web.identity_local_login_allowed(data)
    return provider == "local"


def _start_challenge(purpose, origin, binding):
    challenge = secrets.token_bytes(32)
    web.execute("DELETE FROM passkey_challenges WHERE expires_at <= NOW()")
    web.execute(
        "INSERT INTO passkey_challenges (challenge, expires_at) VALUES (%s, NOW() + INTERVAL 5 MINUTE)",
        (challenge,),
    )
    session[f"passkey_{purpose}"] = [bytes_to_base64url(challenge), origin, binding]
    return challenge


def _consume_challenge(purpose, origin, binding):
    state = session.pop(f"passkey_{purpose}", None)
    if not state or state[1:] != [origin, binding]:
        raise PasskeyError("This passkey request expired. Start again.")
    challenge = base64url_to_bytes(state[0])
    with web.identity_transaction():
        pending = web.query_one(
            "SELECT challenge FROM passkey_challenges WHERE challenge=%s AND expires_at > NOW() FOR UPDATE",
            (challenge,),
        )
        if pending is None:
            raise PasskeyError("This passkey request expired. Start again.")
        web.execute("DELETE FROM passkey_challenges WHERE challenge=%s", (challenge,))
    return challenge


def _check_client_data(client_data_json):
    if parse_client_data_json(client_data_json).cross_origin:
        raise PasskeyError("Use passkeys from this site directly.")


def start_login(desktop_request_id=None):
    rp_id, origin = _relying_party()
    binding = ["desktop", desktop_request_id] if desktop_request_id else session.get("user_id")
    return generate_authentication_options(
        rp_id=rp_id,
        challenge=_start_challenge("login", origin, binding),
        user_verification=UserVerificationRequirement.REQUIRED,
    )


def finish_login(credential_json, settings, desktop_request_id=None):
    rp_id, origin = _relying_party()
    user_id = None if desktop_request_id else session.get("user_id")
    binding = ["desktop", desktop_request_id] if desktop_request_id else user_id
    challenge = _consume_challenge("login", origin, binding)
    credential = parse_authentication_credential_json(credential_json)
    _check_client_data(credential.response.client_data_json)

    with web.identity_transaction():
        record = web.query_one(
            """SELECT users.*, user_passkeys.public_key, user_passkeys.sign_count
               FROM user_passkeys JOIN users ON users.id=user_passkeys.user_id
               WHERE user_passkeys.rp_id=%s AND user_passkeys.credential_id=%s FOR UPDATE""",
            (rp_id, credential.raw_id),
        )
        if (
            not local_account(record)
            or (user_id is not None and str(record["id"]) != str(user_id))
            or not credential.response.user_handle
            or credential.response.user_handle != record["passkey_user_handle"]
            or web.user_account_is_expired(record)
            or not web.email_sign_in_allowed(record)
            or (web.demo_mode_maintenance_block_enabled(settings)
                and not web.demo_mode_maintenance_username_matches(record["username"]))
        ):
            raise PasskeyError("Could not sign in with this passkey.")
        result = verify_authentication_response(
            credential=credential,
            expected_challenge=challenge,
            expected_rp_id=rp_id,
            expected_origin=origin,
            credential_public_key=record["public_key"],
            credential_current_sign_count=record["sign_count"],
            require_user_verification=True,
        )
        web.execute(
            "UPDATE user_passkeys SET sign_count=%s, last_used_at=NOW() WHERE rp_id=%s AND credential_id=%s",
            (result.new_sign_count, rp_id, result.credential_id),
        )
    return record


def passkey_list(user_id):
    return web.query_all(
        """SELECT credential_id, label, rp_id, created_at, last_used_at FROM user_passkeys
           WHERE user_id=%s ORDER BY created_at DESC, label, rp_id""",
        (user_id,),
    )


def can_confirm_password(user):
    return local_account(user) or (user or {}).get("auth_provider") == "ldap"


def delete_request(actor, target_id, *, can_manage=None):
    if not AVAILABLE:
        return jsonify(success=False, message="Passkeys are unavailable on this server."), 503
    if web.demo_mode_enabled():
        return jsonify(success=False, message="Passkeys cannot be deleted in demo mode."), 403
    if not can_confirm_password(actor):
        return jsonify(success=False, message="This sign-in provider does not support password confirmation here."), 403
    try:
        _relying_party()
        rp_id = request.form.get("rp_id", "")
        credential = request.form.get("credential_id", "")
        if not rp_id or len(rp_id) > 253 or not rp_id.isascii() or not 1 <= len(credential) <= 1364:
            raise PasskeyError("Select a passkey to delete.")
        credential_id = base64.b64decode(credential, altchars=b"-_", validate=True)
    except (PasskeyError, ValueError) as exc:
        message = str(exc) if isinstance(exc, PasskeyError) else "Select a passkey to delete."
        return jsonify(success=False, message=message), 400

    actor_id = actor["id"]
    limited = web.check_rate_limit("passkey-delete-password", actor_id, 5, 60)
    if limited is not None:
        return limited
    password = request.form.get("password", "")
    invalid_password = "Your current password is incorrect."
    if not password:
        return jsonify(success=False, message="Enter your current password."), 400

    directory_dn = ""
    if not local_account(actor):
        config = web.identity_provider_settings()
        if web.configured_identity_provider(config) != "ldap":
            return jsonify(success=False, message="Directory password confirmation is unavailable."), 403
        result = web.authenticate_ldap_user(actor["username"], password, config)
        directory_dn = str(result.get("dn") or "").casefold()
        if not result.get("ok") or not directory_dn:
            message = result.get("error") if result.get("reason") == "connection" else invalid_password
            return jsonify(success=False, message=message or invalid_password), 401

    with web.identity_transaction():
        accounts = web.query_all(
            "SELECT * FROM users WHERE id IN (%s,%s) ORDER BY id FOR UPDATE",
            (actor_id, target_id),
        )
        by_id = {str(account["id"]): account for account in accounts}
        current_actor = by_id.get(str(actor_id))
        target = by_id.get(str(target_id))
        if not current_actor or not target:
            return jsonify(success=False, message="User not found."), 404
        if can_manage is not None:
            if not web.is_admin_user(current_actor) or not can_manage(current_actor, target):
                return jsonify(success=False, message="You cannot manage this user's passkeys."), 403
        elif str(actor_id) != str(target_id):
            return jsonify(success=False, message="You can only delete your own passkeys here."), 403
        if (
            web.user_account_is_expired(current_actor)
            or web.user_requires_password_change(current_actor)
            or not web.active_user_session_record(session.get("web_session_id"), actor_id)
        ):
            return jsonify(success=False, message="Sign in again before deleting a passkey."), 403
        if directory_dn:
            valid_password = (
                current_actor.get("auth_provider") == "ldap"
                and str(current_actor.get("external_id") or "").casefold() == directory_dn
            )
        else:
            valid_password = local_account(current_actor) and web.verify_local_password(password, current_actor)
        if not valid_password:
            return jsonify(success=False, message=invalid_password), 401
        target_key = (target_id, rp_id, credential_id)
        deleted_key = web.query_one(
            "SELECT label FROM user_passkeys WHERE user_id=%s AND rp_id=%s AND credential_id=%s FOR UPDATE",
            target_key,
        )
        if deleted_key is None:
            return jsonify(success=False, message="This passkey is no longer registered."), 404
        web.execute("DELETE FROM user_passkeys WHERE user_id=%s AND rp_id=%s AND credential_id=%s", target_key)
    web.app.logger.info("Passkey deleted for user %s by user %s", target_id, actor_id)
    queue_account_security_email(target, "passkey_deleted", passkey_name=deleted_key["label"])
    if can_manage is None:
        session["user_settings_flash"] = "Passkey deleted."
    else:
        session["manage_users_flash"] = {"message": "Passkey deleted.", "type": "success"}
    return jsonify(success=True)


def options_response(options):
    response = jsonify(success=True, options=json.loads(options_to_json(options)))
    response.cache_control.no_store = True
    return response


def _enrollment_binding(account):
    return hmac.new(
        web.app.secret_key.encode(),
        f'{session["web_session_id"]}:{account["id"]}:{account["password"]}'.encode(),
        hashlib.sha256,
    ).hexdigest()


def _start_enrollment(user_id, rp_id, origin):
    with web.identity_transaction():
        account = web.query_one("SELECT * FROM users WHERE id=%s FOR UPDATE", (user_id,))
        password = request.form.get("password", "")
        if not local_account(account) or not password or not web.verify_local_password(password, account):
            raise PasskeyError("Enter your current password to add a passkey.")
        handle = account["passkey_user_handle"]
        if handle is None:
            handle = secrets.token_bytes(32)
            web.execute("UPDATE users SET passkey_user_handle=%s WHERE id=%s", (handle, user_id))

    existing = web.query_all(
        "SELECT credential_id FROM user_passkeys WHERE user_id=%s AND rp_id=%s",
        (user_id, rp_id),
    )
    return options_response(generate_registration_options(
        rp_id=rp_id,
        rp_name="Open Paging Server",
        user_id=handle,
        user_name=account["username"],
        user_display_name=account["display_name"] or account["username"],
        challenge=_start_challenge("enrollment", origin, _enrollment_binding(account)),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=row["credential_id"]) for row in existing],
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            require_resident_key=True,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
    ))


def _finish_enrollment(user_id, rp_id, origin):
    account = web.query_one("SELECT id, password FROM users WHERE id=%s", (user_id,))
    if not account:
        raise PasskeyError("Sign in again before adding a passkey.")
    binding = _enrollment_binding(account)
    challenge = _consume_challenge("enrollment", origin, binding)
    credential = parse_registration_credential_json(request.form.get("credential", ""))
    _check_client_data(credential.response.client_data_json)
    result = verify_registration_response(
        credential=credential,
        expected_challenge=challenge,
        expected_rp_id=rp_id,
        expected_origin=origin,
        require_user_verification=True,
    )
    if not 1 <= len(result.credential_id) <= 1023:
        raise PasskeyError("The authenticator returned an invalid credential.")

    label = request.form.get("label", "").strip()[:80] or "Passkey"
    try:
        with web.identity_transaction():
            account = web.query_one("SELECT * FROM users WHERE id=%s FOR UPDATE", (user_id,))
            if (
                not local_account(account)
                or web.user_requires_password_change(account)
                or binding != _enrollment_binding(account)
                or not web.active_user_session_record(session["web_session_id"], user_id)
            ):
                raise PasskeyError("Sign in again before adding a passkey.")
            web.execute(
                """INSERT INTO user_passkeys (user_id, rp_id, credential_id, public_key, sign_count, label)
                   VALUES (%s,%s,%s,%s,%s,%s)""",
                (user_id, rp_id, result.credential_id, result.credential_public_key, result.sign_count, label),
            )
    except IntegrityError as exc:
        if exc.args[0] != 1062:
            raise
        raise PasskeyError("This passkey is already registered.") from exc
    queue_account_security_email(account, "passkey_created", passkey_name=label)
    session["user_settings_flash"] = "Passkey added."
    return jsonify(success=True)


def enrollment_request():
    if not AVAILABLE:
        return jsonify(success=False, message="Passkeys are unavailable on this server."), 503
    user = web.require_user()
    if not isinstance(user, dict) or not local_account(user) or web.user_requires_password_change(user):
        return jsonify(success=False, message="Sign in with a local account to add a passkey."), 403
    action = request.form.get("action")
    if action == "delete":
        return delete_request(user, user["id"])
    if web.demo_mode_enabled():
        return jsonify(success=False, message="Passkeys cannot be added in demo mode."), 403
    try:
        rp_id, origin = _relying_party()
        if action == "start":
            limited = web.check_rate_limit("passkey-enrollment", user["id"], 5, 60)
            if limited is not None:
                return limited
            return _start_enrollment(user["id"], rp_id, origin)
        if action == "finish":
            return _finish_enrollment(user["id"], rp_id, origin)
        raise PasskeyError("Invalid passkey request.")
    except PasskeyError as exc:
        return jsonify(success=False, message=str(exc)), 400
    except (WebAuthnException, ValueError, TypeError):
        return jsonify(success=False, message="Could not register this passkey. Try again."), 400
