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


def send_email(to_addr, subject, body_text, body_html=None):
    """Send one email. Raises on failure so the caller can report it."""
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


def send_reset_email(user):
    """Build the reset link and email it. Returns True on success."""
    token = make_reset_token(user)
    link = url_for("portal_auth.reset_with_token", token=token, _external=True)
    clinic = current_app.config.get("PORTAL_CLINIC_NAME", "AJOSE Herbal Care")
    subject = f"{clinic} — password reset"
    text = (
        f"Hello {user.full_name},\n\n"
        f"Someone asked to reset the password for your {clinic} staff account "
        f"({user.username}).\n\n"
        f"Open this link to set a new password (valid for 1 hour):\n{link}\n\n"
        f"If you did not ask for this, ignore this email — your password stays "
        f"unchanged.\n\n— {clinic} · Ajose health App"
    )
    html = (
        f"<p>Hello {user.full_name},</p>"
        f"<p>Someone asked to reset the password for your <b>{clinic}</b> staff "
        f"account (<code>{user.username}</code>).</p>"
        f"<p><a href='{link}' style='background:#174f31;color:#fff;padding:10px 18px;"
        f"border-radius:8px;text-decoration:none'>Set a new password</a></p>"
        f"<p style='color:#666;font-size:13px'>This link is valid for 1 hour. "
        f"If you did not ask for this, ignore this email.</p>"
        f"<p style='color:#999;font-size:12px'>— {clinic} · Ajose health App</p>"
    )
    send_email(user.email, subject, text, html)
    return True
