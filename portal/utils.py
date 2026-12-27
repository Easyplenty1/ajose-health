"""Shared helpers for EASYPLENTY POS."""
from datetime import datetime, date
from functools import wraps
from flask import abort, current_app
from flask_login import current_user
from .models import db, AuditLog, Patient, Sale


def money(n, symbol=None):
    if symbol is None:
        try:
            from .models import Setting
            s = db.session.get(Setting, "currency_symbol")
            symbol = (s.value if s else None) or current_app.config.get("PORTAL_CURRENCY", "₦")
        except Exception:
            symbol = current_app.config.get("PORTAL_CURRENCY", "₦")
    try:
        return f"{symbol}{float(n or 0):,.2f}"
    except (TypeError, ValueError):
        return f"{symbol}0.00"


def role_required(*allowed):
    """Restrict to staff roles; bounce non-staff sessions to login."""
    from flask import redirect, url_for
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            from .models import StaffUser
            if not current_user.is_authenticated:
                return redirect(url_for("portal_auth.login"))
            if not isinstance(current_user._get_current_object(), StaffUser):
                return redirect(url_for("portal_auth.login"))
            if current_user.role != "admin" and current_user.role not in allowed:
                abort(403)
            return fn(*a, **kw)
        return wrapper
    return deco


def audit(action, details="", user_id=None):
    if user_id is None and current_user.is_authenticated:
        user_id = current_user.id
    db.session.add(AuditLog(user_id=user_id, action=action, details=str(details)))
    db.session.commit()


def gen_patient_code():
    today_prefix = "P" + datetime.now().strftime("%y%m")
    n = db.session.query(Patient).filter(
        Patient.patient_code.like(f"{today_prefix}%")).count()
    return f"{today_prefix}{n + 1:04d}"


def gen_receipt_no():
    today_prefix = "R" + datetime.now().strftime("%y%m%d")
    n = db.session.query(Sale).filter(
        Sale.receipt_no.like(f"{today_prefix}%")).count()
    return f"{today_prefix}{n + 1:04d}"


def get_setting(key, default=""):
    from .models import Setting
    s = db.session.get(Setting, key)
    return s.value if s else default


def set_setting(key, value):
    from .models import Setting
    s = db.session.get(Setting, key)
    if s:
        s.value = str(value)
    else:
        db.session.add(Setting(key=key, value=str(value)))
    db.session.commit()


def fmt_dt(dt_obj):
    if not dt_obj:
        return ""
    return dt_obj.strftime("%Y-%m-%d %H:%M")




# ─────────────────────────── returns helpers ───────────────────────────
def local_date_of(dt_obj):
    """The calendar date of a stored timestamp, for same-day checks."""
    if dt_obj is None:
        return None
    return dt_obj.date() if hasattr(dt_obj, "date") else dt_obj


def gen_return_no():
    """A unique return number, like RET260612 0001."""
    from .models import SaleReturn
    prefix = "RET" + datetime.now().strftime("%y%m%d")
    n = db.session.query(SaleReturn).filter(
        SaleReturn.return_no.like(f"{prefix}%")).count()
    return f"{prefix}{n + 1:04d}"


def add_with_unique_number(make_obj, field, gen_fn, tries=5):
    """Add an object whose <field> must be unique, retrying the generated
    number if two happen to collide. Returns the added (unflushed) object."""
    last_err = None
    for _ in range(max(1, tries)):
        obj = make_obj()
        setattr(obj, field, gen_fn())
        db.session.add(obj)
        try:
            db.session.flush()
            return obj
        except Exception as e:      # unique clash -> roll back this add, retry
            last_err = e
            db.session.rollback()
    raise last_err
