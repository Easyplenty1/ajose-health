"""Authentication blueprint."""
from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify
from flask_login import login_user, logout_user, login_required, current_user

from sqlalchemy import func
from .models import db, StaffUser
from .utils import audit
from . import _home_for


def _find_user(username):
    """Look up a staff account by username, ignoring capitalisation, so
    'Nurse', 'NURSE' and 'nurse' all match the same account (spelling must
    still be correct). Falls back to an exact match."""
    username = (username or "").strip()
    if not username:
        return None
    u = StaffUser.query.filter(func.lower(StaffUser.username) == username.lower()).first()
    if u:
        return u
    u = StaffUser.query.filter_by(username=username).first()
    if u:
        return u
    # also allow signing in with the email address
    if "@" in username:
        u = StaffUser.query.filter(func.lower(StaffUser.email) == username.lower()).first()
    return u

bp = Blueprint("portal_auth", __name__)


# ── Brute-force throttle ────────────────────────────────────────────
# On the clinic LAN an attacker had to be in the building. On the open
# internet anyone can hammer this form, so failed attempts are counted
# per username+IP and locked out for a window.
from datetime import datetime, timedelta
_ATTEMPTS = {}


def _throttle_key():
    ip = (request.headers.get("X-Forwarded-For", request.remote_addr or "?")
          .split(",")[0].strip())
    return f"{(request.form.get('username') or '').strip().lower()}|{ip}"


def _locked_out():
    from flask import current_app
    limit = current_app.config.get("PORTAL_LOGIN_MAX_TRIES", 6)
    window = timedelta(minutes=current_app.config.get("PORTAL_LOGIN_WINDOW_MIN", 15))
    key = _throttle_key()
    hits = [t for t in _ATTEMPTS.get(key, []) if datetime.utcnow() - t < window]
    _ATTEMPTS[key] = hits
    return len(hits) >= limit, window


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return _home_for(current_user)

    if request.method == "POST":
        blocked, window = _locked_out()
        if blocked:
            audit("LOGIN_BLOCKED", f"user={request.form.get('username')}")
            flash(f"Too many failed attempts. Try again in "
                  f"{int(window.total_seconds() // 60)} minutes.", "danger")
            return render_template("portal/auth/login.html")

        username = (request.form.get("username") or "").strip()
        password = (request.form.get("password") or "").strip()
        user = _find_user(username)

        if user and user.active and user.check_password(password):
            from flask import session
            session.permanent = True
            login_user(user, remember=False)
            _ATTEMPTS.pop(_throttle_key(), None)
            audit("LOGIN", f"role={user.role}", user_id=user.id)
            flash(f"Welcome, {user.full_name}.", "success")
            return _home_for(user)

        # One generic message. Never reveal whether the username exists,
        # whether it's deactivated, or how long the password was.
        _ATTEMPTS.setdefault(_throttle_key(), []).append(datetime.utcnow())
        audit("LOGIN_FAIL", f"user={username}")
        flash("Invalid username or password.", "danger")

    return render_template("portal/auth/login.html")


@bp.route("/lock")
def lock():
    """Quick-unlock screen: open with a PIN or the phone fingerprint."""
    if current_user.is_authenticated:
        return _home_for(current_user)
    return render_template("portal/auth/lock.html")


@bp.route("/pin-login", methods=["POST"])
def pin_login():
    """Quick unlock: open the app with the account's short PIN."""
    blocked, window = _locked_out()
    if blocked:
        return jsonify(ok=False, error="locked",
                       minutes=int(window.total_seconds() // 60)), 429
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    pin = (data.get("pin") or "").strip()
    user = _find_user(username)
    if user and user.active and user.check_pin(pin):
        from flask import session
        session.permanent = True
        login_user(user, remember=False)
        _ATTEMPTS.pop(_throttle_key(), None)
        audit("PIN_LOGIN", f"role={user.role}", user_id=user.id)
        return jsonify(ok=True, redirect=url_for("portal_main.index"))
    _ATTEMPTS.setdefault(_throttle_key(), []).append(datetime.utcnow())
    audit("PIN_LOGIN_FAIL", f"user={username}")
    return jsonify(ok=False, error="bad_pin"), 401


@bp.route("/set-pin", methods=["POST"])
@login_required
def set_pin():
    """Set or change the quick-unlock PIN (in My account)."""
    data = request.get_json(silent=True) or request.form
    pin = (data.get("pin") or "").strip()
    confirm = (data.get("confirm") or pin).strip()
    if not pin.isdigit() or not (4 <= len(pin) <= 8):
        return jsonify(ok=False, error="PIN must be 4 to 8 digits."), 400
    if pin != confirm:
        return jsonify(ok=False, error="PINs do not match."), 400
    current_user.set_pin(pin)
    db.session.commit()
    audit("PIN_SET")
    return jsonify(ok=True)


@bp.route("/clear-pin", methods=["POST"])
@login_required
def clear_pin():
    current_user.set_pin(None)
    db.session.commit()
    audit("PIN_CLEAR")
    return jsonify(ok=True)


@bp.route("/logout")
@login_required
def logout():
    audit("LOGOUT")
    logout_user()
    flash("You have been logged out.", "info")
    return redirect(url_for("portal_auth.login"))


@bp.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    if request.method == "POST":
        cur = request.form.get("current") or ""
        new = request.form.get("new") or ""
        confirm = request.form.get("confirm") or ""
        if not current_user.check_password(cur):
            flash("Current password is incorrect.", "danger")
        elif len(new) < 4:
            flash("New password must be at least 4 characters.", "warning")
        elif new != confirm:
            flash("Passwords do not match.", "warning")
        else:
            current_user.set_password(new)
            db.session.commit()
            audit("PASSWORD_CHANGE")
            flash("Password updated.", "success")
            return redirect(url_for("portal_main.index"))
    return render_template("portal/auth/change_password.html")


# ─────── SECURITY QUESTIONS (set / update) ───────
@bp.route("/security-questions", methods=["GET", "POST"])
@login_required
def security_questions():
    """Each user sets two questions + answers used for password recovery."""
    if request.method == "POST":
        q1 = (request.form.get("q1") or "").strip()
        a1 = (request.form.get("a1") or "").strip()
        q2 = (request.form.get("q2") or "").strip()
        a2 = (request.form.get("a2") or "").strip()
        if not (q1 and a1 and q2 and a2):
            flash("All four fields are required.", "warning")
        elif q1 == q2:
            flash("Pick two different questions.", "warning")
        else:
            current_user.sec_q1 = q1
            current_user.sec_a1 = StaffUser.normalize_answer(a1)
            current_user.sec_q2 = q2
            current_user.sec_a2 = StaffUser.normalize_answer(a2)
            db.session.commit()
            audit("SECURITY_QUESTIONS_SET")
            flash("Security questions saved. You can now use Forgot Password if needed.",
                  "success")
            return redirect(url_for("portal_main.index"))
    return render_template("portal/auth/security_questions.html")


# ─────── FORGOT PASSWORD (no login required) ───────
@bp.route("/forgot", methods=["GET", "POST"])
def forgot():
    """Reset password via security questions."""
    if request.method == "POST":
        step = request.form.get("step") or "1"
        username = (request.form.get("username") or "").strip()
        user = _find_user(username)

        if step == "1":
            # Look up the user and show their security questions
            if not user:
                flash("No user with that username.", "danger")
                return render_template("portal/auth/forgot.html", step=1)
            if not (user.sec_q1 and user.sec_q2):
                flash("This user hasn't set security questions yet. "
                      "Ask the admin to reset their password from Users → Reset PW.",
                      "warning")
                return render_template("portal/auth/forgot.html", step=1)
            return render_template("portal/auth/forgot.html", step=2, user=user)

        if step == "2":
            # Verify the answers and set the new password
            a1 = request.form.get("a1") or ""
            a2 = request.form.get("a2") or ""
            new = request.form.get("new") or ""
            confirm = request.form.get("confirm") or ""
            if not user:
                flash("Session expired. Start again.", "warning")
                return render_template("portal/auth/forgot.html", step=1)
            if not user.check_security_answers(a1, a2):
                flash("Wrong answers. Try again, or ask the admin to reset.", "danger")
                audit("FORGOT_PW_FAIL", f"user={username}", user_id=user.id)
                return render_template("portal/auth/forgot.html", step=2, user=user)
            if len(new) < 4:
                flash("New password must be at least 4 characters.", "warning")
                return render_template("portal/auth/forgot.html", step=2, user=user)
            if new != confirm:
                flash("Passwords do not match.", "warning")
                return render_template("portal/auth/forgot.html", step=2, user=user)
            user.set_password(new)
            db.session.commit()
            audit("FORGOT_PW_RESET", f"user={username}", user_id=user.id)
            flash("Password reset. You can now log in with the new password.", "success")
            return redirect(url_for("portal_auth.login"))

    return render_template("portal/auth/forgot.html", step=1)


# ─────── FORGOT PASSWORD VIA EMAIL (no login required) ───────
@bp.route("/forgot-email", methods=["GET", "POST"])
def forgot_email():
    """Email a time-limited reset link to a staff member's saved address."""
    from . import mailer
    if request.method == "POST":
        ident = (request.form.get("ident") or "").strip()
        user = (_find_user(ident)
                or StaffUser.query.filter(StaffUser.email.ilike(ident)).first())
        # Always show the same message — never reveal whether an account exists.
        generic = ("If an account with that username or email exists and has an "
                   "email on file, a reset link has been sent. Check the inbox.")
        if not mailer.mail_available():
            flash("Email is not set up on this server yet. Use the security question "
                  "reset instead, or ask the admin.", "warning")
            return render_template("portal/auth/forgot_email.html")
        if user and user.active and user.email:
            try:
                mailer.send_reset_email(user)
                audit("FORGOT_EMAIL_SENT", f"user={user.username}", user_id=user.id)
            except Exception as e:
                print(f"[EMAIL RESET] send failed for {user.username}: {e}")
                audit("FORGOT_EMAIL_FAIL", f"user={user.username}")
        flash(generic, "info")
        # Show the code entry box so the user can type the 6 digit code now.
        return render_template("portal/auth/forgot_email.html", sent=True,
                               ident=(ident if user else ""))
    return render_template("portal/auth/forgot_email.html")


@bp.route("/reset-code", methods=["POST"])
def reset_with_code():
    """Set a new password using the 6 digit code emailed to the user."""
    from . import mailer
    ident = (request.form.get("ident") or "").strip()
    code = (request.form.get("code") or "").strip()
    new = request.form.get("new") or ""
    confirm = request.form.get("confirm") or ""
    user = (_find_user(ident)
            or StaffUser.query.filter(StaffUser.email.ilike(ident)).first())
    if not user or not mailer.verify_reset_code(user, code):
        flash("Wrong or expired code. Check the email again, or send a new one.", "danger")
        audit("RESET_CODE_FAIL", f"ident={ident}")
        return render_template("portal/auth/forgot_email.html", sent=True, ident=ident)
    if len(new) < 4:
        flash("New password must be at least 4 characters.", "warning")
        return render_template("portal/auth/forgot_email.html", sent=True, ident=ident)
    if new != confirm:
        flash("Passwords do not match.", "warning")
        return render_template("portal/auth/forgot_email.html", sent=True, ident=ident)
    user.set_password(new)
    db.session.commit()
    mailer.clear_reset_code(user)
    audit("RESET_CODE_OK", f"user={user.username}", user_id=user.id)
    flash("Password reset. You can now log in with the new password.", "success")
    return redirect(url_for("portal_auth.login"))


@bp.route("/reset/<token>", methods=["GET", "POST"])
def reset_with_token(token):
    """Set a new password from a valid emailed token."""
    from . import mailer
    user = mailer.verify_reset_token(token)
    if not user:
        flash("This reset link is invalid or has expired. Request a new one.", "danger")
        return redirect(url_for("portal_auth.forgot_email"))
    if request.method == "POST":
        new = request.form.get("new") or ""
        confirm = request.form.get("confirm") or ""
        if len(new) < 4:
            flash("New password must be at least 4 characters.", "warning")
            return render_template("portal/auth/reset_token.html", token=token, user=user)
        if new != confirm:
            flash("Passwords do not match.", "warning")
            return render_template("portal/auth/reset_token.html", token=token, user=user)
        user.set_password(new)
        db.session.commit()
        audit("EMAIL_PW_RESET", f"user={user.username}", user_id=user.id)
        flash("Password reset. You can now log in with the new password.", "success")
        return redirect(url_for("portal_auth.login"))
    return render_template("portal/auth/reset_token.html", token=token, user=user)


# ---------------------------------------------------------------------------
# Windows Hello / passkey unlock on the PC (system PIN, face, fingerprint).
# Uses WebAuthn with the PC's own platform authenticator. Works at the PC's
# own address (localhost), which the browser treats as a secure context. The
# biometric never leaves the PC; only a public key and a counter are stored.
# ---------------------------------------------------------------------------
import json as _json
from flask import session
from .models import WebAuthnCredential

try:
    from webauthn import (generate_registration_options, verify_registration_response,
                          generate_authentication_options, verify_authentication_response,
                          options_to_json)
    from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
    from webauthn.helpers.structs import (PublicKeyCredentialDescriptor,
        AuthenticatorSelectionCriteria, AuthenticatorAttachment,
        ResidentKeyRequirement, UserVerificationRequirement)
    _WEBAUTHN_OK = True
except Exception:
    _WEBAUTHN_OK = False


def _rp():
    """Relying-party id and origin from the current request. On the PC this is
    'localhost'. WebAuthn forbids bare IP addresses, so over a LAN IP the browser
    itself refuses Hello; that is why phones keep their own native unlock."""
    host = (request.host or "localhost")
    hostname = host.split(":")[0]
    origin = request.host_url.rstrip("/")
    return hostname, origin, "Ajose health App"


@bp.route("/webauthn/supported.json")
def webauthn_supported():
    return jsonify(ok=_WEBAUTHN_OK)


@bp.route("/webauthn/register/begin", methods=["POST"])
@login_required
def webauthn_register_begin():
    if not _WEBAUTHN_OK:
        return jsonify(ok=False, error="unavailable"), 501
    rp_id, origin, rp_name = _rp()
    existing = WebAuthnCredential.query.filter_by(user_id=current_user.id).all()
    exclude = [PublicKeyCredentialDescriptor(id=base64url_to_bytes(c.credential_id)) for c in existing]
    opts = generate_registration_options(
        rp_id=rp_id, rp_name=rp_name,
        user_id=str(current_user.id).encode(),
        user_name=current_user.username,
        user_display_name=(current_user.full_name or current_user.username),
        authenticator_selection=AuthenticatorSelectionCriteria(
            authenticator_attachment=AuthenticatorAttachment.PLATFORM,
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.REQUIRED),
        exclude_credentials=exclude)
    session["wa_chal"] = bytes_to_base64url(opts.challenge)
    return options_to_json(opts), 200, {"Content-Type": "application/json"}


@bp.route("/webauthn/register/complete", methods=["POST"])
@login_required
def webauthn_register_complete():
    if not _WEBAUTHN_OK:
        return jsonify(ok=False, error="unavailable"), 501
    rp_id, origin, _ = _rp()
    try:
        chal = base64url_to_bytes(session.get("wa_chal", ""))
        ver = verify_registration_response(
            credential=request.get_data(as_text=True),
            expected_challenge=chal, expected_rp_id=rp_id, expected_origin=origin)
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 400
    cred = WebAuthnCredential(
        user_id=current_user.id,
        credential_id=bytes_to_base64url(ver.credential_id),
        public_key=bytes_to_base64url(ver.credential_public_key),
        sign_count=ver.sign_count or 0, label="Windows Hello")
    db.session.add(cred)
    db.session.commit()
    audit("WEBAUTHN_ADD", f"user={current_user.username}", user_id=current_user.id)
    return jsonify(ok=True)


@bp.route("/webauthn/has", methods=["POST"])
def webauthn_has():
    data = request.get_json(silent=True) or {}
    user = _find_user((data.get("username") or "").strip())
    n = WebAuthnCredential.query.filter_by(user_id=user.id).count() if user else 0
    return jsonify(ok=True, has=bool(n))


@bp.route("/webauthn/login/begin", methods=["POST"])
def webauthn_login_begin():
    if not _WEBAUTHN_OK:
        return jsonify(ok=False, error="unavailable"), 501
    rp_id, origin, _ = _rp()
    data = request.get_json(silent=True) or {}
    user = _find_user((data.get("username") or "").strip())
    if not user:
        return jsonify(ok=False, error="no_user"), 404
    creds = WebAuthnCredential.query.filter_by(user_id=user.id).all()
    if not creds:
        return jsonify(ok=False, error="no_hello"), 404
    allow = [PublicKeyCredentialDescriptor(id=base64url_to_bytes(c.credential_id)) for c in creds]
    opts = generate_authentication_options(
        rp_id=rp_id, allow_credentials=allow,
        user_verification=UserVerificationRequirement.REQUIRED)
    session["wa_chal"] = bytes_to_base64url(opts.challenge)
    session["wa_user"] = user.id
    return options_to_json(opts), 200, {"Content-Type": "application/json"}


@bp.route("/webauthn/login/complete", methods=["POST"])
def webauthn_login_complete():
    if not _WEBAUTHN_OK:
        return jsonify(ok=False, error="unavailable"), 501
    rp_id, origin, _ = _rp()
    uid = session.get("wa_user")
    try:
        body = request.get_data(as_text=True)
        body_json = _json.loads(body)
        cred = WebAuthnCredential.query.filter_by(credential_id=body_json.get("id")).first()
        if not cred or cred.user_id != uid:
            return jsonify(ok=False, error="unknown_credential"), 400
        ver = verify_authentication_response(
            credential=body, expected_challenge=base64url_to_bytes(session.get("wa_chal", "")),
            expected_rp_id=rp_id, expected_origin=origin,
            credential_public_key=base64url_to_bytes(cred.public_key),
            credential_current_sign_count=cred.sign_count or 0,
            require_user_verification=True)
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 400
    cred.sign_count = ver.new_sign_count
    db.session.commit()
    user = db.session.get(StaffUser, uid)
    if not user:
        return jsonify(ok=False), 400
    login_user(user, remember=False)
    audit("WEBAUTHN_LOGIN", f"user={user.username}", user_id=user.id)
    return jsonify(ok=True, redirect=url_for("portal_main.index"))


@bp.route("/complete-setup", methods=["GET", "POST"])
@login_required
def complete_setup():
    """First-time setup: the staff member must add an email and choose a new
    password before using the app. Reached automatically by the setup gate."""
    import re
    u = current_user
    if request.method == "POST":
        email = (request.form.get("email") or "").strip()
        new = request.form.get("new") or ""
        confirm = request.form.get("confirm") or ""
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            flash("Enter a valid email address.", "warning")
            return render_template("portal/auth/complete_setup.html", email=email)
        if len(new) < 4:
            flash("Your new password must be at least 4 characters.", "warning")
            return render_template("portal/auth/complete_setup.html", email=email)
        if new != confirm:
            flash("The two passwords do not match.", "warning")
            return render_template("portal/auth/complete_setup.html", email=email)
        u.email = email
        u.set_password(new)
        u.must_setup = False
        db.session.commit()
        audit("COMPLETE_SETUP", f"user={u.username}", user_id=u.id)
        flash("All set. Your email and new password are saved.", "success")
        return redirect(url_for("portal_main.index"))
    return render_template("portal/auth/complete_setup.html", email=(u.email or ""))
