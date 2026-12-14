"""Account email states shared by web and desktop authentication."""

EMAIL_PENDING = 0
EMAIL_UNVERIFIED = 1
EMAIL_VERIFIED = 2


def email_sign_in_allowed(user):
    return not str(user.get("email") or "").strip() or str(user.get("email_verified")) != str(EMAIL_PENDING)
