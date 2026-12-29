"""
Email + password-reset-token helpers for the Ajose health App.

Reset tokens are SIGNED (itsdangerous), not stored — so there is no new
table and a token cannot be forged or reused after it expires. Email is
sent over SMTP using settings read from config/env, so you can point it at
Gmail or any provider without code changes.
"""
import smtplib
from email.message import EmailMessage
from flask import current_app, url_for
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

_SALT = "ajose-portal-password-reset"
TOKEN_MAX_AGE = 3600  # seconds (1 hour)


def _serializer():
    secret = current_app.config.get("SECRET_KEY") or "dev-only"
    return URLSafeTimedSerializer(secret, salt=_SALT)


def _pw_fingerprint(user):
    """A short fingerprint of the CURRENT password hash. Werkzeug hashes share
    a constant prefix (e.g. 'scrypt:32768:8:1$'), so we hash the whole value
    and keep a slice — this genuinely changes when the password changes."""
    import hashlib
    return hashlib.sha256((user.password or "").encode()).hexdigest()[:16]


def make_reset_token(user):
    """A signed token tying this reset to the user AND their current password
    fingerprint — so the link stops working the moment the password changes."""
    return _serializer().dumps({"uid": user.id, "pw": _pw_fingerprint(user)})


def verify_reset_token(token, max_age=TOKEN_MAX_AGE):
    """Return the StaffUser for a valid, unexpired token, else None."""
    from .models import StaffUser
    try:
        data = _serializer().loads(token, max_age=max_age)
    except (BadSignature, SignatureExpired):
        return None
    from .extensions import db
    user = db.session.get(StaffUser, data.get("uid"))
    if not user:
        return None
    # invalidate the link once the password has changed
    if _pw_fingerprint(user) != data.get("pw"):
        return None
    return user


# ───────────────────────────── SMTP send ─────────────────────────────
def smtp_settings():
    """SMTP settings, preferring what the admin entered in the app (saved as
    settings) over the config/env defaults. Lets the clinic set up email from
    the Email page with no code or environment changes."""
    from .utils import get_setting
    c = current_app.config

    def g(skey, ckey):
        v = (get_setting(skey, "") or "").strip()
        return v if v else (c.get(ckey, "") or "")

    user = g("smtp_user", "PORTAL_SMTP_USER")
    return {
        "host": g("smtp_host", "PORTAL_SMTP_HOST"),
        "port": g("smtp_port", "PORTAL_SMTP_PORT") or "587",
        "user": user,
        "pw":   g("smtp_password", "PORTAL_SMTP_PASSWORD"),
        "ssl":  g("smtp_ssl", "PORTAL_SMTP_SSL"),
        "from": g("mail_from", "PORTAL_MAIL_FROM") or user,
    }


def smtp_configured():
    s = smtp_settings()
    return bool(s["host"] and s["user"] and s["pw"] and s["from"])


def mail_available():
    """True if email can be sent, by SMTP or through the Google cloud script
    (which sends from the clinic's Gmail). So recovery works with no SMTP setup."""
    if smtp_configured():
        return True
    try:
        from .cloud import cloud_configured
        return cloud_configured()
    except Exception:
        return False


def _send_via_cloud(to_addr, subject, body_text, body_html=None):
    """Send one email through the Google cloud script (from the clinic's Gmail)."""
    from .cloud import _cloud_post
    j = _cloud_post("sendmail", {"to": to_addr, "subject": subject,
                                 "body": body_text, "html": body_html or ""}, timeout=30)
    if not (isinstance(j, dict) and j.get("ok")):
        raise RuntimeError((isinstance(j, dict) and j.get("error")) or "cloud mail failed")


def send_email(to_addr, subject, body_text, body_html=None):
    """Send one email. Raises on failure so the caller can report it. Uses SMTP
    when it is set up, otherwise the Google cloud script (the clinic's Gmail)."""
    if not smtp_configured():
        return _send_via_cloud(to_addr, subject, body_text, body_html)
    s = smtp_settings()
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = s["from"]
    msg["To"] = to_addr
    msg.set_content(body_text)
    if body_html:
        msg.add_alternative(body_html, subtype="html")

    host = s["host"]
    port = int(s["port"] or 587)
    user = s["user"]
    pw   = s["pw"]
    use_ssl = str(s["ssl"]).lower() in ("1", "true", "yes")

    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=20) as s:
            s.login(user, pw)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=20) as s:
            s.ehlo()
            # Upgrade to TLS when the server supports it (Gmail etc. do).
            if s.has_extn("starttls"):
                s.starttls()
                s.ehlo()
            # Only authenticate if the server asks for it (some relays don't).
            if s.has_extn("auth"):
                s.login(user, pw)
            s.send_message(msg)


RESET_CODE_TTL = 1800  # seconds (30 minutes)


def make_reset_code(user):
    """Make a 6 digit reset code and keep it for this user for a short time, so a
    staff member can get back in by typing the code instead of opening the link."""
    import random
    import time
    import json as _j
    from .utils import set_setting
    code = "%06d" % random.randint(0, 999999)
    set_setting("pwreset_%s" % user.id,
                _j.dumps({"code": code, "exp": int(time.time()) + RESET_CODE_TTL}))
    return code


def verify_reset_code(user, typed):
    """True if this user's stored code matches and has not expired."""
    import time
    import json as _j
    from .utils import get_setting
    if not user:
        return False
    raw = get_setting("pwreset_%s" % user.id, "")
    if not raw:
        return False
    try:
        d = _j.loads(raw)
    except Exception:
        return False
    if int(d.get("exp", 0)) < int(time.time()):
        return False
    typed = "".join(ch for ch in str(typed or "") if ch.isdigit())
    return bool(typed) and str(d.get("code")) == typed


def clear_reset_code(user):
    from .utils import set_setting
    try:
        if user:
            set_setting("pwreset_%s" % user.id, "")
    except Exception:
        pass


def send_reset_email(user):
    """Email both a 6 digit code and a reset link. Returns True on success."""
    token = make_reset_token(user)
    link = url_for("portal_auth.reset_with_token", token=token, _external=True)
    code = make_reset_code(user)
    clinic = current_app.config.get("PORTAL_CLINIC_NAME", "AJOSE Herbal Care")
    subject = f"{clinic}: password reset"
    text = (
        f"Hello {user.full_name},\n\n"
        f"Someone asked to reset the password for your {clinic} staff account "
        f"({user.username}).\n\n"
        f"Your reset code is: {code}\n"
        f"Type this code in the app to set a new password. The code lasts 30 minutes.\n\n"
        f"Or open this link to set a new password (valid for 1 hour):\n{link}\n\n"
        f"If you did not ask for this, ignore this email and your password stays "
        f"the same.\n\n{clinic}, Ajose health App"
    )
    html = (
        f"<p>Hello {user.full_name},</p>"
        f"<p>Someone asked to reset the password for your <b>{clinic}</b> staff "
        f"account (<code>{user.username}</code>).</p>"
        f"<p>Your reset code is:</p>"
        f"<p style='font-size:26px;font-weight:800;letter-spacing:4px;color:#13294b'>{code}</p>"
        f"<p style='color:#555;font-size:13px'>Type this code in the app to set a new "
        f"password. It lasts 30 minutes.</p>"
        f"<p>Or set it straight from here:</p>"
        f"<p><a href='{link}' style='background:#174f31;color:#fff;padding:10px 18px;"
        f"border-radius:8px;text-decoration:none'>Set a new password</a></p>"
        f"<p style='color:#666;font-size:13px'>The link is valid for 1 hour. "
        f"If you did not ask for this, ignore this email.</p>"
        f"<p style='color:#999;font-size:12px'>{clinic}, Ajose health App</p>"
    )
    send_email(user.email, subject, text, html)
    return True
