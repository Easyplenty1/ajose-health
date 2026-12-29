"""Admin blueprint — dashboard, users, stock (menu/products), services, settings,
   backup, restore."""
import json
import threading
from datetime import date, datetime
from flask import (Blueprint, render_template, request, redirect, url_for,
                   flash, jsonify, make_response, abort, current_app, g)
from flask_login import login_required, current_user
from sqlalchemy import func

from .models import (db, StaffUser, Stock, Service, Sale, SaleItem,
                     Visit, Vital, Prescription, Patient, Setting,
                     Message, AuditLog, Partner, ProfitShare,
                     Expense, RiskEntry, ParkedCart, TestRecord, ParkedCase, SaleReturn, ReturnItem)
from .utils import role_required, audit, get_setting, set_setting

bp = Blueprint("portal_admin", __name__)


# ── Offline idempotency (same safety as the clinic side) ────────────────
# Admin entries captured on the phone while offline carry a one-time "_idem"
# token so a later send can never save the same thing twice.
@bp.before_request
def _admin_idem_check():
    if request.method == "POST":
        tok = (request.form.get("_idem") or "").strip()
        if tok:
            from .models import IdemKey
            try:
                if db.session.get(IdemKey, tok):
                    if request.headers.get("X-Offline-Replay"):
                        return ("ALREADY_SAVED", 200)
                    flash("This entry was already saved.", "info")
                    return redirect(url_for("portal_main.index"))
            except Exception:
                db.session.rollback()
            g._idem_token = tok


@bp.after_request
def _admin_idem_store(resp):
    tok = getattr(g, "_idem_token", None)
    if tok and resp.status_code < 400:
        try:
            from .models import IdemKey
            if not db.session.get(IdemKey, tok):
                db.session.add(IdemKey(token=tok, route=request.path[:160]))
                db.session.commit()
        except Exception:
            db.session.rollback()
    return resp


# ═══════════════════════════════ DASHBOARD ════════════════════════
APP_VERSION = "3.2.0"


def _ver_tuple(s):
    out = []
    for part in str(s or "").split("."):
        num = "".join(ch for ch in part if ch.isdigit())
        out.append(int(num) if num else 0)
    return tuple(out) or (0,)


@bp.route("/updates", methods=["GET", "POST"])
@login_required
@role_required("admin")
def updates():
    """Check for a newer version. The admin sets an 'update manifest' URL (a JSON
    file you host that reads {"version": "3.3.0", "url": "https://.../Setup.exe",
    "notes": "..."}). 'Check now' fetches it and reports if a newer build exists.
    It never installs by itself; it shows the download link for you to run."""
    import json as _json
    from urllib.request import urlopen, Request
    if request.method == "POST" and request.form.get("action") == "save_url":
        set_setting("update_url", (request.form.get("update_url") or "").strip())
        flash("Update URL saved.", "success")
        return redirect(url_for("portal_admin.updates"))

    update_url = get_setting("update_url", "") or ""
    result = None
    if request.method == "POST" and request.form.get("action") == "check":
        if not update_url:
            result = {"error": "Set an update URL first."}
        else:
            try:
                req = Request(update_url, headers={"User-Agent": "AJOSE-Portal"})
                with urlopen(req, timeout=8) as r:
                    data = _json.loads(r.read().decode("utf-8", "replace"))
                latest = str(data.get("version", "")).strip()
                dl = str(data.get("url", "")).strip()
                notes = str(data.get("notes", "")).strip()
                newer = _ver_tuple(latest) > _ver_tuple(APP_VERSION)
                result = {"latest": latest, "url": dl, "notes": notes, "newer": newer}
            except Exception as e:
                result = {"error": "Could not check: %s" % e}
    return render_template("portal/admin/updates.html",
                           current=APP_VERSION, update_url=update_url, result=result)


@bp.route("/")
@login_required
@role_required("admin")
def dashboard():
    today = date.today()

    n_orders = db.session.query(func.count(Sale.id)).filter(
        func.date(Sale.created_at) == today).scalar() or 0
    revenue = db.session.query(func.coalesce(func.sum(Sale.total), 0)).filter(
        func.date(Sale.created_at) == today).scalar() or 0

    profit = db.session.query(
        func.coalesce(func.sum((SaleItem.unit_price - SaleItem.cost_price) * SaleItem.qty), 0)
    ).join(Sale, Sale.id == SaleItem.sale_id).filter(
        func.date(Sale.created_at) == today
    ).scalar() or 0

    has_cost = db.session.query(func.count(Stock.id)).filter(
        Stock.cost_price > 0).scalar() or 0

    def by_method(m):
        return db.session.query(func.coalesce(func.sum(Sale.total), 0)).filter(
            func.date(Sale.created_at) == today,
            Sale.payment_method == m).scalar() or 0

    cash     = by_method("CASH")
    transfer = by_method("TRANSFER")
    card     = by_method("CARD") + by_method("POS")

    top_products = db.session.query(
        SaleItem.name,
        func.sum(SaleItem.qty).label("qty"),
        func.sum(SaleItem.subtotal).label("rev"),
    ).join(Sale, Sale.id == SaleItem.sale_id).filter(
        func.date(Sale.created_at) == today,
        SaleItem.item_type == "STOCK"
    ).group_by(SaleItem.name).order_by(func.sum(SaleItem.subtotal).desc()).limit(8).all()

    cashier_perf = db.session.query(
        StaffUser.full_name,
        func.count(Sale.id).label("sales"),
        func.coalesce(func.sum(Sale.total), 0).label("rev"),
    ).join(Sale, Sale.cashier_id == StaffUser.id).filter(
        func.date(Sale.created_at) == today
    ).group_by(StaffUser.id).order_by(func.coalesce(func.sum(Sale.total), 0).desc()).all()

    # ── INVENTORY VALUE (Menu / Products totals) ──────────────────
    active_stock = Stock.query.filter_by(active=True).all()
    inv_cost_value  = sum(s.cost_value  for s in active_stock)
    inv_sell_value  = sum(s.sell_value  for s in active_stock)
    inv_profit_pot  = inv_sell_value - inv_cost_value
    inv_total_items = len(active_stock)
    inv_total_bottles = sum(s.bottle_qty or 0 for s in active_stock)
    inv_total_pieces  = sum(s.piece_qty  or 0 for s in active_stock)

    # ── LOW-STOCK / ABOUT-TO-FINISH ───────────────────────────────
    # An item is "low" if (bottle_qty <= reorder_level).  We also flag:
    #   - "OUT" when bottle_qty == 0 AND piece_qty == 0
    #   - "LOW" when bottle_qty <= reorder_level (but not zero)
    out_of_stock = []
    low_stock    = []
    for s in active_stock:
        bq = s.bottle_qty or 0
        pq = s.piece_qty or 0
        rl = s.reorder_level or 0
        if bq == 0 and pq == 0:
            out_of_stock.append(s)
        elif bq <= rl:
            low_stock.append(s)
    # Sort: lowest stock first
    out_of_stock.sort(key=lambda s: s.name.lower())
    low_stock.sort(key=lambda s: (s.bottle_qty or 0, s.name.lower()))

    # LAN URLs — show admin how other devices connect
    lan_urls = []

    return render_template(
        "portal/admin/dashboard.html",
        n_orders=n_orders, revenue=revenue, profit=profit,
        has_cost=has_cost, cash=cash, transfer=transfer, card=card,
        top_products=top_products, cashier_perf=cashier_perf,
        inv_cost_value=inv_cost_value, inv_sell_value=inv_sell_value,
        inv_profit_pot=inv_profit_pot, inv_total_items=inv_total_items,
        inv_total_bottles=inv_total_bottles, inv_total_pieces=inv_total_pieces,
        out_of_stock=out_of_stock, low_stock=low_stock,
        lan_urls=lan_urls,
    )


# ═══════════════════════════════ USERS ════════════════════════════
@bp.route("/users")
@login_required
@role_required("admin")
def users():
    users = StaffUser.query.order_by(StaffUser.role, StaffUser.username).all()
    return render_template("portal/admin/users.html", users=users)


@bp.route("/users/new", methods=["GET", "POST"])
@login_required
@role_required("admin")
def user_new():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        full_name = (request.form.get("full_name") or "").strip()
        role = request.form.get("role") or ""
        password = request.form.get("password") or ""
        if not username or not full_name or role not in ("admin","cashier","doctor","nurse"):
            flash("Fill every field correctly.", "warning")
            return redirect(url_for("portal_admin.user_new"))
        if StaffUser.query.filter_by(username=username).first():
            flash("Username already exists.", "danger")
            return redirect(url_for("portal_admin.user_new"))
        if len(password) < 4:
            flash("Password must be at least 4 characters.", "warning")
            return redirect(url_for("portal_admin.user_new"))
        u = StaffUser(username=username, full_name=full_name, role=role,
                      email=(request.form.get("email") or "").strip() or None)
        u.set_password(password)
        u.must_setup = True   # force them to set their own email + password on first login
        db.session.add(u)
        db.session.commit()
        audit("USER_CREATE", f"user={u.username} role={u.role}")
        flash(f"StaffUser {u.username} created.", "success")
        return redirect(url_for("portal_admin.users"))
    return render_template("portal/admin/user_form.html", user=None)


@bp.route("/users/<int:uid>/edit", methods=["GET", "POST"])
@login_required
@role_required("admin")
def user_edit(uid):
    u = db.session.get(StaffUser, uid) or abort(404)
    if request.method == "POST":
        new_full = (request.form.get("full_name") or "").strip()
        new_role = request.form.get("role") or u.role
        if not new_full:
            flash("Full name required.", "warning")
            return redirect(request.url)
        if new_role not in ("admin","cashier","doctor","nurse"):
            flash("Invalid role.", "warning")
            return redirect(request.url)
        if u.id == current_user.id and new_role != "admin":
            flash("You cannot change your own role away from admin.", "warning")
            return redirect(request.url)
        u.full_name = new_full
        u.role = new_role
        u.email = (request.form.get("email") or "").strip() or None
        new_username = (request.form.get("username") or "").strip()
        if new_username and new_username != u.username:
            if StaffUser.query.filter(StaffUser.username == new_username, StaffUser.id != u.id).first():
                flash("Username already taken.", "danger")
                return redirect(request.url)
            u.username = new_username
        db.session.commit()
        audit("USER_UPDATE", f"user={u.username}")
        flash("User updated.", "success")
        return redirect(url_for("portal_admin.users"))
    return render_template("portal/admin/user_form.html", user=u)


@bp.route("/users/<int:uid>/reset", methods=["POST"])
@login_required
@role_required("admin")
def user_reset(uid):
    u = db.session.get(StaffUser, uid) or abort(404)
    new = request.form.get("new") or ""
    if len(new) < 4:
        flash("Password must be at least 4 characters.", "warning")
        return redirect(url_for("portal_admin.users"))
    u.set_password(new)
    u.must_setup = True   # make them set their own password (and email) next login
    db.session.commit()
    audit("USER_RESET_PW", f"user={u.username}")
    flash(f"Password reset for {u.username}.", "success")
    return redirect(url_for("portal_admin.users"))


@bp.route("/users/<int:uid>/toggle", methods=["POST"])
@login_required
@role_required("admin")
def user_toggle(uid):
    u = db.session.get(StaffUser, uid) or abort(404)
    if u.id == current_user.id:
        flash("You cannot deactivate your own account.", "warning")
        return redirect(url_for("portal_admin.users"))
    u.active = not u.active
    db.session.commit()
    audit("USER_TOGGLE", f"user={u.username} active={u.active}")
    flash(f"{u.username} is now {'active' if u.active else 'inactive'}.", "info")
    return redirect(url_for("portal_admin.users"))


@bp.route("/users/<int:uid>/delete", methods=["POST"])
@login_required
@role_required("admin")
def user_delete(uid):
    u = db.session.get(StaffUser, uid) or abort(404)
    if u.id == current_user.id:
        flash("You cannot delete your own account.", "warning")
        return redirect(url_for("portal_admin.users"))
    if u.role == "admin":
        n_admins = StaffUser.query.filter_by(role="admin", active=True).count()
        if n_admins <= 1:
            flash("Cannot delete the last admin.", "danger")
            return redirect(url_for("portal_admin.users"))

    # Detach foreign-key references rather than blocking
    Visit.query.filter_by(nurse_id=u.id).update({"nurse_id": None})
    Visit.query.filter_by(doctor_id=u.id).update({"doctor_id": None})
    Visit.query.filter_by(cashier_id=u.id).update({"cashier_id": None})
    Sale.query.filter_by(cashier_id=u.id).update({"cashier_id": None})
    Vital.query.filter_by(nurse_id=u.id).update({"nurse_id": None})
    Prescription.query.filter_by(doctor_id=u.id).update({"doctor_id": None})
    Patient.query.filter_by(created_by=u.id).update({"created_by": None})
    AuditLog.query.filter_by(user_id=u.id).update({"user_id": None})
    Message.query.filter(
        (Message.sender_id == u.id) | (Message.recipient_id == u.id)
    ).delete(synchronize_session=False)

    username = u.username
    db.session.delete(u)
    db.session.commit()
    audit("USER_DELETE", f"user={username}")
    flash(f"StaffUser {username} deleted permanently.", "success")
    return redirect(url_for("portal_admin.users"))


# ═══════════════════════════════ STOCK / MENU / PRODUCTS ═════════════
@bp.route("/stock")
@login_required
@role_required("admin")
def stock():
    q = (request.args.get("q") or "").strip()
    cat = (request.args.get("cat") or "").strip().upper()
    query = Stock.query.filter_by(active=True)
    if q:
        like = f"%{q}%"
        query = query.filter(db.or_(Stock.name.ilike(like),
                                    Stock.category.ilike(like)))
    if cat and cat != "ALL":
        query = query.filter(Stock.category.ilike(cat))
    items = query.order_by(Stock.id.desc()).all()
    categories = sorted({s.category.upper() for s in Stock.query.filter_by(active=True).all()
                         if s.category})
    gt_bottles = sum(s.bottle_qty or 0 for s in items)
    gt_pieces  = sum(s.piece_qty  or 0 for s in items)
    gt_cost    = sum(s.cost_value for s in items)
    gt_sell    = sum(s.sell_value for s in items)
    gt_profit  = sum(s.profit_value for s in items)
    return render_template("portal/admin/stock.html",
        items=items, q=q, cat=(cat or "ALL"), categories=categories,
        gt_bottles=gt_bottles, gt_pieces=gt_pieces,
        gt_cost=gt_cost, gt_sell=gt_sell, gt_profit=gt_profit)


@bp.route("/stock/new", methods=["GET", "POST"])
@bp.route("/stock/<int:sid>/edit", methods=["GET", "POST"])
@login_required
@role_required("admin")
def stock_form(sid=None):
    s = db.session.get(Stock, sid) if sid else Stock()
    if sid and not s:
        abort(404)
    if request.method == "POST":
        try:
            s.name           = request.form["name"].strip()
            s.category       = ((request.form.get("category") or "").strip().upper()) or None
            s.bottle_qty     = int(request.form.get("bottle_qty") or 0)
            s.pcs_per_bottle = int(request.form.get("pcs_per_bottle") or 1) or 1
            s.piece_qty      = int(request.form.get("piece_qty") or 0)
            s.unit_price     = float(request.form.get("unit_price") or 0)
            s.piece_price    = float(request.form.get("piece_price") or 0)
            s.cost_price     = float(request.form.get("cost_price") or 0)
            s.splittable     = bool(request.form.get("splittable"))
            s.reorder_level  = int(request.form.get("reorder_level") or 5)
            exp = request.form.get("expiry_date")
            s.expiry_date    = datetime.strptime(exp, "%Y-%m-%d").date() if exp else None
            s.notes          = (request.form.get("notes") or "").strip() or None
        except ValueError:
            flash("Invalid number/date.", "danger")
            return redirect(request.url)
        if not sid:
            db.session.add(s)
        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            flash(f"Save failed: {e}", "danger")
            return redirect(request.url)
        audit("STOCK_SAVE", f"name={s.name}")
        flash("Product saved.", "success")
        return redirect(url_for("portal_admin.stock"))
    return render_template("portal/admin/stock_form.html", item=s)


@bp.route("/stock/<int:sid>/delete", methods=["POST"])
@login_required
@role_required("admin")
def stock_delete(sid):
    s = db.session.get(Stock, sid) or abort(404)
    name = s.name
    db.session.delete(s)
    db.session.commit()
    audit("STOCK_DELETE", f"name={name}")
    if request.is_json:
        return jsonify(ok=True)
    flash(f"Product {name} deleted.", "success")
    return redirect(url_for("portal_admin.stock"))


@bp.route("/stock/delete-selected", methods=["POST"])
@login_required
@role_required("admin")
def stock_delete_selected():
    data = request.get_json(silent=True) or {}
    ids = data.get("ids") or []
    if not ids:
        return jsonify(ok=False, error="Nothing selected"), 400
    n = Stock.query.filter(Stock.id.in_(ids)).delete(synchronize_session=False)
    db.session.commit()
    audit("STOCK_BULK_DELETE", f"count={n}")
    return jsonify(ok=True, deleted=n)


# ── Inline-editable cells on the stock table ──
INLINE_FIELDS = {
    "name":            "str",
    "category":        "str",
    "bottle_qty":      "int",
    "pcs_per_bottle":  "int",
    "piece_qty":       "int",
    "unit_price":      "float",
    "piece_price":     "float",
    "cost_price":      "float",
}


@bp.route("/stock/<int:sid>/inline", methods=["POST"])
@login_required
@role_required("admin")
def stock_inline(sid):
    s = db.session.get(Stock, sid) or abort(404)
    data = request.get_json(silent=True) or {}
    field = data.get("field")
    value = data.get("value", "")
    if field not in INLINE_FIELDS:
        return jsonify(ok=False, error=f"Field '{field}' not editable"), 400
    kind = INLINE_FIELDS[field]
    try:
        if kind == "int":
            v = int(float(value or 0))
        elif kind == "float":
            v = float(value or 0)
        else:
            v = str(value or "").strip()
            if field == "category":
                v = v.upper() or None
            else:
                v = v[:120]
    except (ValueError, TypeError) as e:
        return jsonify(ok=False, error=f"Bad value: {e}"), 400
    setattr(s, field, v)
    if field == "pcs_per_bottle" and (v or 0) <= 0:
        s.pcs_per_bottle = 1
    db.session.commit()
    audit("STOCK_INLINE_EDIT", f"id={sid} {field}={v}")
    return jsonify(
        ok=True, value=getattr(s, field),
        cost_value=s.cost_value, sell_value=s.sell_value,
        profit_value=s.profit_value, bottle_qty=s.bottle_qty,
    )


# ═══════════════════════════════ SERVICES ════════════════════════════
@bp.route("/services")
@login_required
@role_required("admin")
def services():
    services = Service.query.order_by(Service.name).all()
    return render_template("portal/admin/services.html", services=services)


@bp.route("/services/new", methods=["GET", "POST"])
@bp.route("/services/<int:sid>/edit", methods=["GET", "POST"])
@login_required
@role_required("admin")
def service_form(sid=None):
    s = db.session.get(Service, sid) if sid else Service()
    if sid and not s:
        abort(404)
    if request.method == "POST":
        s.name     = request.form["name"].strip()
        s.category = (request.form.get("category") or "").strip() or None
        try:
            s.price = float(request.form.get("price") or 0)
        except ValueError:
            flash("Invalid price.", "danger")
            return redirect(request.url)
        if not sid:
            db.session.add(s)
        db.session.commit()
        audit("SERVICE_SAVE", f"name={s.name}")
        flash("Service saved.", "success")
        return redirect(url_for("portal_admin.services"))
    return render_template("portal/admin/service_form.html", service=s)


@bp.route("/services/<int:sid>/toggle", methods=["POST"])
@login_required
@role_required("admin")
def service_toggle(sid):
    s = db.session.get(Service, sid) or abort(404)
    s.active = not s.active
    db.session.commit()
    return redirect(url_for("portal_admin.services"))


@bp.route("/services/<int:sid>/delete", methods=["POST"])
@login_required
@role_required("admin")
def service_delete(sid):
    s = db.session.get(Service, sid) or abort(404)
    name = s.name
    # If this service is referenced by any historical sale items, deleting
    # would break the audit trail. Mark inactive instead.
    has_history = SaleItem.query.filter_by(
        item_type="SERVICE", item_id=s.id
    ).first() is not None
    if has_history:
        s.active = False
        db.session.commit()
        audit("SERVICE_DEACTIVATE", f"name={name} (has sale history)")
        flash(f"'{name}' was deactivated (it appears in past sales, so it "
              f"cannot be fully deleted without breaking history).", "info")
    else:
        db.session.delete(s)
        db.session.commit()
        audit("SERVICE_DELETE", f"name={name}")
        flash(f"Service '{name}' deleted.", "success")
    return redirect(url_for("portal_admin.services"))


@bp.route("/services/bulk-delete", methods=["POST"])
@login_required
@role_required("admin")
def service_bulk_delete():
    """Delete or deactivate a list of selected services."""
    ids_raw = request.form.getlist("ids")
    try:
        ids = [int(x) for x in ids_raw if x]
    except ValueError:
        flash("Bad selection.", "danger")
        return redirect(url_for("portal_admin.services"))
    if not ids:
        flash("Pick at least one service.", "warning")
        return redirect(url_for("portal_admin.services"))

    deleted = 0
    deactivated = 0
    for sid in ids:
        s = db.session.get(Service, sid)
        if not s:
            continue
        if SaleItem.query.filter_by(item_type="SERVICE", item_id=s.id).first():
            s.active = False
            deactivated += 1
        else:
            db.session.delete(s)
            deleted += 1
    db.session.commit()
    audit("SERVICE_BULK_DELETE",
          f"deleted={deleted} deactivated={deactivated} ids={ids}")
    msg_parts = []
    if deleted: msg_parts.append(f"{deleted} deleted")
    if deactivated: msg_parts.append(f"{deactivated} deactivated (had sales history)")
    flash("Services: " + " · ".join(msg_parts) + ".", "success")
    return redirect(url_for("portal_admin.services"))


@bp.route("/services/delete-all", methods=["POST"])
@login_required
@role_required("admin")
def service_delete_all():
    """Wipe ALL services. Services with sale history become inactive instead
    so the audit trail (and old receipts) remain intact."""
    confirm = (request.form.get("confirm") or "").strip().upper()
    if confirm != "DELETE ALL SERVICES":
        flash("Type 'DELETE ALL SERVICES' to confirm. Nothing was changed.",
              "danger")
        return redirect(url_for("portal_admin.services"))

    deleted = 0
    deactivated = 0
    for s in Service.query.all():
        if SaleItem.query.filter_by(item_type="SERVICE", item_id=s.id).first():
            s.active = False
            deactivated += 1
        else:
            db.session.delete(s)
            deleted += 1
    db.session.commit()
    audit("SERVICE_DELETE_ALL",
          f"deleted={deleted} deactivated={deactivated}")
    flash(f"Deleted all services. Removed {deleted}, "
          f"deactivated {deactivated} (had history and can't be removed).",
          "success")
    return redirect(url_for("portal_admin.services"))


# ═══════════════════════════════ PATIENTS ════════════════════════════
@bp.route("/patients")
@login_required
@role_required("admin", "doctor", "nurse", "cashier")
def patients():
    q = (request.args.get("q") or "").strip()
    query = Patient.query
    if q:
        like = f"%{q}%"
        query = query.filter(db.or_(
            Patient.full_name.ilike(like),
            Patient.phone.ilike(like),
            Patient.patient_code.ilike(like)))
    patients = query.order_by(Patient.id.desc()).limit(500).all()
    return render_template("portal/admin/patients.html", patients=patients, q=q)


# ─── EDIT a patient (admin + nurse + doctor) ───
@bp.route("/patients/<int:pid>/edit", methods=["GET", "POST"])
@login_required
@role_required("admin", "nurse", "doctor")
def patient_edit(pid):
    p = db.session.get(Patient, pid) or abort(404)
    if request.method == "POST":
        def s(field):
            v = (request.form.get(field) or "").strip()
            return v or None
        try:
            p.full_name = (request.form.get("full_name") or "").strip() or p.full_name
            age_raw = (request.form.get("age") or "").strip()
            p.age = int(age_raw) if age_raw else None
            dob_raw = (request.form.get("date_of_birth") or "").strip()
            p.date_of_birth = datetime.strptime(dob_raw, "%Y-%m-%d").date() if dob_raw else None
        except ValueError:
            flash("Age must be a number; DOB must be YYYY-MM-DD.", "warning")
            return redirect(request.url)

        p.sex                 = (request.form.get("sex") or "").upper().strip() or None
        p.marital_status      = s("marital_status")
        p.occupation          = s("occupation")
        p.religion            = s("religion")
        p.tribe               = s("tribe")
        p.state_of_origin     = s("state_of_origin")
        p.phone               = s("phone")
        p.address             = s("address")
        p.nok_name            = s("nok_name")
        p.nok_phone           = s("nok_phone")
        p.nok_relationship    = s("nok_relationship")
        p.blood_group         = s("blood_group")
        p.genotype            = s("genotype")
        p.allergies           = s("allergies")
        p.chronic_conditions  = s("chronic_conditions")
        p.current_medications = s("current_medications")
        p.past_surgeries      = s("past_surgeries")
        p.family_history      = s("family_history")
        p.smokes              = s("smokes")
        p.drinks_alcohol      = s("drinks_alcohol")
        p.hmo_name            = s("hmo_name")
        p.hmo_number          = s("hmo_number")
        p.payment_plan        = s("payment_plan")
        db.session.commit()
        audit("PATIENT_EDIT", f"patient_id={p.id} name={p.full_name}")
        flash(f"Patient {p.full_name} updated.", "success")
        return redirect(url_for("portal_admin.patients"))
    return render_template("portal/admin/patient_form.html", patient=p)


# ─── DELETE a patient (admin only — fully removes medical history) ───
@bp.route("/patients/<int:pid>/delete", methods=["POST"])
@login_required
@role_required("admin")
def patient_delete(pid):
    p = db.session.get(Patient, pid) or abort(404)
    name = p.full_name
    pcode = p.patient_code
    # Count what will be erased so the audit log shows the impact
    n_visits = Visit.query.filter_by(patient_id=p.id).count()
    n_vitals = Vital.query.join(Visit).filter(Visit.patient_id == p.id).count()
    n_rx = Prescription.query.join(Visit).filter(Visit.patient_id == p.id).count()
    n_sales = Sale.query.join(Visit).filter(Visit.patient_id == p.id).count()
    try:
        # Cascade: delete prescriptions, vitals, sales tied to this patient's
        # visits, then the visits themselves, then the patient.
        for v in Visit.query.filter_by(patient_id=p.id).all():
            Prescription.query.filter_by(visit_id=v.id).delete()
            Vital.query.filter_by(visit_id=v.id).delete()
            # SaleItems are cascaded via Sale.items relationship
            for sale in Sale.query.filter_by(visit_id=v.id).all():
                db.session.delete(sale)
            db.session.delete(v)
        db.session.delete(p)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        flash(f"Could not delete patient: {e}", "danger")
        return redirect(url_for("portal_admin.patients"))
    audit("PATIENT_DELETE",
          f"patient_id={pid} name={name} code={pcode} "
          f"deleted_visits={n_visits} vitals={n_vitals} "
          f"rx={n_rx} sales={n_sales}")
    flash(f"Patient '{name}' and ALL their records were deleted "
          f"({n_visits} visits, {n_vitals} vitals, {n_rx} prescriptions, "
          f"{n_sales} sales).", "success")
    return redirect(url_for("portal_admin.patients"))


# ─── ADMIN: Quick Prescription (creates a visit + Rx, sends straight to nurse) ───
@bp.route("/patients/<int:pid>/quick-rx", methods=["GET", "POST"])
@login_required
@role_required("admin")
def quick_rx(pid):
    patient = db.session.get(Patient, pid) or abort(404)
    if request.method == "POST":
        diag = (request.form.get("diagnosis") or "").strip()
        rx   = (request.form.get("prescription") or "").strip()
        complaint = (request.form.get("complaint") or "").strip() or None
        if not diag and not rx:
            flash("Enter diagnosis or prescription first.", "warning")
            return redirect(request.url)

        # Create a visit for this patient that goes straight to the nurse Rx queue
        v = Visit(
            patient_id=patient.id,
            doctor_id=current_user.id,
            complaint=complaint,
            status="WAITING_NURSE_RX",
        )
        db.session.add(v)
        db.session.flush()
        db.session.add(Prescription(
            visit_id=v.id, diagnosis=diag, prescription=rx,
            doctor_id=current_user.id,
        ))
        db.session.commit()
        audit("ADMIN_QUICK_RX", f"visit_id={v.id} patient_id={patient.id}")
        flash(f"Prescription created for {patient.full_name} and sent to nurse.",
              "success")
        return redirect(url_for("portal_admin.patients"))

    return render_template("portal/admin/quick_rx.html", patient=patient)


# ═══════════════════════════════ EARNINGS ══════════════════════════
@bp.route("/earnings")
@login_required
@role_required("admin")
def earnings():
    """Day / Week / Month / Year split: service revenue vs pharmacy revenue."""
    from datetime import date as _d, timedelta
    today = _d.today()
    week_start  = today - timedelta(days=today.weekday())   # Monday this week
    month_start = today.replace(day=1)
    year_start  = today.replace(month=1, day=1)

    def revenue_for(start_d, end_d=None):
        """Returns (services_total, stock_total, grand_total, receipt_count)
        for sales whose DATE(created_at) falls in [start_d, end_d]."""
        end_d = end_d or today
        q = db.session.query(
            SaleItem.item_type,
            func.coalesce(func.sum(SaleItem.subtotal), 0)
        ).join(Sale, Sale.id == SaleItem.sale_id).filter(
            func.date(Sale.created_at) >= start_d,
            func.date(Sale.created_at) <= end_d,
        ).group_by(SaleItem.item_type).all()
        m = {row[0]: float(row[1] or 0) for row in q}
        services = m.get("SERVICE", 0.0)
        stock    = m.get("STOCK",   0.0)
        receipts = db.session.query(func.count(Sale.id)).filter(
            func.date(Sale.created_at) >= start_d,
            func.date(Sale.created_at) <= end_d,
        ).scalar() or 0
        return services, stock, services + stock, int(receipts)

    today_s, today_k, today_g, today_n     = revenue_for(today)
    week_s,  week_k,  week_g,  week_n      = revenue_for(week_start)
    month_s, month_k, month_g, month_n     = revenue_for(month_start)
    year_s,  year_k,  year_g,  year_n      = revenue_for(year_start)

    # Per-day breakdown for the past 14 days (chart-style table)
    daily_rows = []
    for i in range(13, -1, -1):
        d = today - timedelta(days=i)
        s, k, g, n = revenue_for(d, d)
        daily_rows.append({"date": d, "services": s, "stock": k,
                           "total": g, "receipts": n})

    # Per-month breakdown for current year
    monthly_rows = []
    for m in range(1, today.month + 1):
        start = today.replace(month=m, day=1)
        # last day of that month
        if m == 12:
            end = today.replace(month=12, day=31)
        else:
            end = today.replace(month=m+1, day=1) - timedelta(days=1)
        if end > today:
            end = today
        s, k, g, n = revenue_for(start, end)
        monthly_rows.append({
            "label": start.strftime("%B %Y"),
            "services": s, "stock": k, "total": g, "receipts": n,
        })

    # ── ALL-TIME totals (including imported AJOSE history) ─────────
    # Useful confirmation that imported sales are flowing into the system.
    from datetime import date as _date_only
    earliest_sale = db.session.query(func.min(Sale.created_at)).scalar()
    earliest_day = earliest_sale.date() if earliest_sale else today
    all_s, all_k, all_g, all_n = revenue_for(earliest_day)
    ajose_count = db.session.query(func.count(Sale.id)).filter(
        Sale.legacy_cashier_name.isnot(None)
    ).scalar() or 0
    ajose_total = db.session.query(
        func.coalesce(func.sum(Sale.total), 0)
    ).filter(Sale.legacy_cashier_name.isnot(None)).scalar() or 0
    # Also catch imported sales tagged via items but with no legacy name
    if ajose_count == 0:
        ajose_count = db.session.query(func.count(Sale.id.distinct())).join(
            SaleItem, SaleItem.sale_id == Sale.id
        ).filter(SaleItem.name.like("%AJOSE Historical%")).scalar() or 0
        ajose_total = db.session.query(
            func.coalesce(func.sum(Sale.total), 0)
        ).filter(Sale.id.in_(
            db.session.query(SaleItem.sale_id).filter(
                SaleItem.name.like("%AJOSE Historical%")
            )
        )).scalar() or 0

    return render_template("portal/admin/earnings.html",
        today=today,
        today_s=today_s, today_k=today_k, today_g=today_g, today_n=today_n,
        week_s=week_s,   week_k=week_k,   week_g=week_g,   week_n=week_n,
        month_s=month_s, month_k=month_k, month_g=month_g, month_n=month_n,
        year_s=year_s,   year_k=year_k,   year_g=year_g,   year_n=year_n,
        all_s=all_s, all_k=all_k, all_g=all_g, all_n=all_n,
        earliest_day=earliest_day,
        ajose_count=ajose_count, ajose_total=float(ajose_total),
        week_start=week_start, month_start=month_start, year_start=year_start,
        daily_rows=daily_rows, monthly_rows=monthly_rows,
    )


# ═══════════════════════════════ REPORTS ════════════════════════════
# ─── Weekly Accounts (dedicated page) ───
def _weekly_aggregates(d_from=None, d_to=None):
    """Aggregate every week (Mon-Sun) of sales between two dates."""
    from collections import defaultdict
    from datetime import timedelta
    q = db.session.query(Sale.id, Sale.total, Sale.created_at,
                         Sale.payment_method, Sale.cashier_id,
                         Sale.cash_paid, Sale.transfer_paid,
                         Sale.card_paid, Sale.pos_paid)
    if d_from:
        q = q.filter(func.date(Sale.created_at) >= d_from)
    if d_to:
        q = q.filter(func.date(Sale.created_at) <= d_to)
    sales = q.order_by(Sale.created_at).all()

    sale_to_week = {}
    weekly = defaultdict(lambda: {
        "services": 0.0, "stock": 0.0, "total": 0.0, "receipts": 0,
        "cash": 0.0, "transfer": 0.0, "card": 0.0, "pos": 0.0,
    })
    for sid, stotal, scrt, pay, cid, c_paid, t_paid, cd_paid, p_paid in sales:
        if not scrt:
            continue
        d = scrt.date() if hasattr(scrt, "date") else scrt
        monday = d - timedelta(days=d.weekday())
        sale_to_week[sid] = monday
        w = weekly[monday]
        w["receipts"] += 1
        w["total"]    += float(stotal or 0)
        p = (pay or "").upper()
        # Use split amount columns if present (SPLIT sales, or new single-method
        # sales that populated the matching column). Otherwise fall back to
        # attributing the whole total to the payment_method (old sales).
        c_p  = float(c_paid or 0)
        t_p  = float(t_paid or 0)
        cd_p = float(cd_paid or 0)
        p_p  = float(p_paid or 0)
        if (c_p + t_p + cd_p + p_p) > 0:
            w["cash"]     += c_p
            w["transfer"] += t_p
            w["card"]     += cd_p
            w["pos"]      += p_p
        else:
            # Legacy sale — attribute whole total to the recorded method
            if p == "CASH":      w["cash"]     += float(stotal or 0)
            elif p == "TRANSFER":w["transfer"] += float(stotal or 0)
            elif p == "CARD":    w["card"]     += float(stotal or 0)
            elif p == "POS":     w["pos"]      += float(stotal or 0)

    if sale_to_week:
        for it_type, it_sub, sid in db.session.query(
            SaleItem.item_type, SaleItem.subtotal, SaleItem.sale_id
        ).filter(SaleItem.sale_id.in_(list(sale_to_week.keys()))).all():
            wk = sale_to_week.get(sid)
            if wk is None: continue
            if it_type == "SERVICE":
                weekly[wk]["services"] += float(it_sub or 0)
            elif it_type == "STOCK":
                weekly[wk]["stock"]    += float(it_sub or 0)

    rows = []
    for monday, vals in sorted(weekly.items(), reverse=True):
        sunday = monday + timedelta(days=6)
        iso = monday.isocalendar()
        rows.append({
            "monday":   monday, "sunday": sunday,
            "label":    f"{monday.strftime('%b %d')} – {sunday.strftime('%b %d, %Y')}",
            "iso_week": iso[1], "iso_year": iso[0],
            **vals,
        })
    return rows


def _monthly_aggregates(d_from=None, d_to=None):
    """Aggregate every month of sales."""
    from collections import defaultdict
    from datetime import date as _d
    q = db.session.query(Sale.id, Sale.total, Sale.created_at,
                         Sale.payment_method,
                         Sale.cash_paid, Sale.transfer_paid,
                         Sale.card_paid, Sale.pos_paid)
    if d_from:
        q = q.filter(func.date(Sale.created_at) >= d_from)
    if d_to:
        q = q.filter(func.date(Sale.created_at) <= d_to)
    sales = q.order_by(Sale.created_at).all()

    sale_to_month = {}
    monthly = defaultdict(lambda: {
        "services": 0.0, "stock": 0.0, "total": 0.0, "receipts": 0,
        "cash": 0.0, "transfer": 0.0, "card": 0.0, "pos": 0.0,
    })
    for sid, stotal, scrt, pay, c_paid, t_paid, cd_paid, p_paid in sales:
        if not scrt: continue
        d = scrt.date() if hasattr(scrt, "date") else scrt
        first = d.replace(day=1)
        sale_to_month[sid] = first
        m = monthly[first]
        m["receipts"] += 1
        m["total"]    += float(stotal or 0)
        p = (pay or "").upper()
        c_p  = float(c_paid or 0)
        t_p  = float(t_paid or 0)
        cd_p = float(cd_paid or 0)
        p_p  = float(p_paid or 0)
        if (c_p + t_p + cd_p + p_p) > 0:
            m["cash"]     += c_p
            m["transfer"] += t_p
            m["card"]     += cd_p
            m["pos"]      += p_p
        else:
            if p == "CASH":      m["cash"]     += float(stotal or 0)
            elif p == "TRANSFER":m["transfer"] += float(stotal or 0)
            elif p == "CARD":    m["card"]     += float(stotal or 0)
            elif p == "POS":     m["pos"]      += float(stotal or 0)

    if sale_to_month:
        for it_type, it_sub, sid in db.session.query(
            SaleItem.item_type, SaleItem.subtotal, SaleItem.sale_id
        ).filter(SaleItem.sale_id.in_(list(sale_to_month.keys()))).all():
            mn = sale_to_month.get(sid)
            if mn is None: continue
            if it_type == "SERVICE":
                monthly[mn]["services"] += float(it_sub or 0)
            elif it_type == "STOCK":
                monthly[mn]["stock"]    += float(it_sub or 0)

    rows = []
    for first, vals in sorted(monthly.items(), reverse=True):
        rows.append({
            "first": first,
            "label": first.strftime('%B %Y'),
            "iso_year": first.year,
            "month_num": first.month,
            **vals,
        })
    return rows


@bp.route("/weekly-accounts")
@login_required
@role_required("admin")
def weekly_accounts():
    """Dedicated page: weekly account totals, every week with at least 1 sale."""
    from datetime import date as _d
    d_from = request.args.get("from") or ""
    d_to   = request.args.get("to") or ""
    rows = _weekly_aggregates(d_from or None, d_to or None)
    grand = {
        "services": sum(r["services"] for r in rows),
        "stock":    sum(r["stock"]    for r in rows),
        "total":    sum(r["total"]    for r in rows),
        "receipts": sum(r["receipts"] for r in rows),
        "cash":     sum(r["cash"]     for r in rows),
        "transfer": sum(r["transfer"] for r in rows),
        "card":     sum(r["card"]     for r in rows),
        "pos":      sum(r["pos"]      for r in rows),
    }
    return render_template("portal/admin/weekly_accounts.html",
                           rows=rows, grand=grand,
                           d_from=d_from, d_to=d_to)


@bp.route("/monthly-accounts")
@login_required
@role_required("admin")
def monthly_accounts():
    """Dedicated page: monthly account totals, every month with at least 1 sale."""
    from datetime import date as _d
    d_from = request.args.get("from") or ""
    d_to   = request.args.get("to") or ""
    rows = _monthly_aggregates(d_from or None, d_to or None)
    grand = {
        "services": sum(r["services"] for r in rows),
        "stock":    sum(r["stock"]    for r in rows),
        "total":    sum(r["total"]    for r in rows),
        "receipts": sum(r["receipts"] for r in rows),
        "cash":     sum(r["cash"]     for r in rows),
        "transfer": sum(r["transfer"] for r in rows),
        "card":     sum(r["card"]     for r in rows),
        "pos":      sum(r["pos"]      for r in rows),
    }
    return render_template("portal/admin/monthly_accounts.html",
                           rows=rows, grand=grand,
                           d_from=d_from, d_to=d_to)


@bp.route("/weekly-accounts/export.<fmt>")
@login_required
@role_required("admin")
def weekly_accounts_export(fmt):
    rows = _weekly_aggregates(
        request.args.get("from") or None,
        request.args.get("to") or None,
    )
    headers = ["Week", "ISO Week", "Year", "Receipts",
               "Services (₦)", "Pharmacy (₦)", "Cash (₦)",
               "Transfer (₦)", "Card (₦)", "POS (₦)", "TOTAL (₦)"]
    data = [[r["label"], r["iso_week"], r["iso_year"], r["receipts"],
             r["services"], r["stock"], r["cash"], r["transfer"],
             r["card"], r["pos"], r["total"]] for r in rows]
    return _xlsx_or_csv(data, headers,
                        f"weekly_accounts_{date.today().isoformat()}", fmt)


@bp.route("/monthly-accounts/export.<fmt>")
@login_required
@role_required("admin")
def monthly_accounts_export(fmt):
    rows = _monthly_aggregates(
        request.args.get("from") or None,
        request.args.get("to") or None,
    )
    headers = ["Month", "Year", "Month No.", "Receipts",
               "Services (₦)", "Pharmacy (₦)", "Cash (₦)",
               "Transfer (₦)", "Card (₦)", "POS (₦)", "TOTAL (₦)"]
    data = [[r["label"], r["iso_year"], r["month_num"], r["receipts"],
             r["services"], r["stock"], r["cash"], r["transfer"],
             r["card"], r["pos"], r["total"]] for r in rows]
    return _xlsx_or_csv(data, headers,
                        f"monthly_accounts_{date.today().isoformat()}", fmt)


@bp.route("/reports")
@login_required
@role_required("admin")
def reports():
    from datetime import date as _d, timedelta
    # Default range: last 90 days so imported AJOSE history is visible by default
    d_from = request.args.get("from") or (_d.today() - timedelta(days=90)).isoformat()
    d_to   = request.args.get("to")   or _d.today().isoformat()
    rows = db.session.query(Sale, StaffUser.full_name, Patient.full_name).outerjoin(
        StaffUser, StaffUser.id == Sale.cashier_id
    ).outerjoin(Visit, Visit.id == Sale.visit_id
    ).outerjoin(Patient, Patient.id == Visit.patient_id
    ).filter(func.date(Sale.created_at) >= d_from,
             func.date(Sale.created_at) <= d_to
    ).order_by(Sale.created_at.desc(), Sale.id.desc()).all()
    total = sum(r[0].total for r in rows)

    # Categorise each sale: services-only / stock-only / mixed
    # Also detect if it's an AJOSE-imported sale (any item with that tag)
    sale_kind = {}
    is_imported = {}
    for sale, _c, _p in rows:
        kinds = {it.item_type for it in sale.items}
        if kinds == {"SERVICE"}:        sale_kind[sale.id] = "service"
        elif kinds == {"STOCK"}:        sale_kind[sale.id] = "stock"
        else:                           sale_kind[sale.id] = "mixed"
        # AJOSE-imported = has the historical tag OR a legacy cashier name
        is_imported[sale.id] = bool(sale.legacy_cashier_name) or \
            any("AJOSE Historical" in (it.name or "") for it in sale.items)

    # Count imports separately for the summary
    imported_count = sum(1 for v in is_imported.values() if v)
    imported_total = sum(s.total for s, _c, _p in rows if is_imported.get(s.id))

    # Subtotals per kind
    service_total = sum(it.subtotal for sale, _c, _p in rows
                        for it in sale.items if it.item_type == "SERVICE")
    stock_total   = sum(it.subtotal for sale, _c, _p in rows
                        for it in sale.items if it.item_type == "STOCK")

    # Per-service breakdown for the "Services Rendered" card
    service_breakdown = {}
    for sale, _c, _p in rows:
        for it in sale.items:
            if it.item_type != "SERVICE":
                continue
            row = service_breakdown.setdefault(it.name, {"count": 0, "amount": 0.0})
            row["count"]  += it.qty
            row["amount"] += it.subtotal
    service_breakdown = sorted(
        [{"name": k, **v} for k, v in service_breakdown.items()],
        key=lambda r: -r["amount"])

    # ── WEEKLY BREAKDOWN (every week with at least 1 sale, all-time) ──
    # Each "week" runs Monday → Sunday (ISO week). We aggregate Services
    # vs Stock totals + receipt count + total for every week that has
    # any sale, then sort newest first.
    from collections import defaultdict
    weekly_data = defaultdict(lambda: {
        "services": 0.0, "stock": 0.0, "total": 0.0, "receipts": 0
    })
    # Pull every sale + its items in one query for speed
    all_sales = db.session.query(
        Sale.id, Sale.total, Sale.created_at
    ).order_by(Sale.created_at).all()
    # Group sales by week key
    sale_to_week = {}
    for sid, stotal, scrt in all_sales:
        if not scrt:
            continue
        d = scrt.date() if hasattr(scrt, 'date') else scrt
        # Monday of that week
        monday = d - timedelta(days=d.weekday())
        sale_to_week[sid] = monday
        weekly_data[monday]["receipts"] += 1
        weekly_data[monday]["total"]    += float(stotal or 0)
    # Now split services vs stock for each week
    if sale_to_week:
        for it_type, it_subtotal, it_sale_id in db.session.query(
            SaleItem.item_type, SaleItem.subtotal, SaleItem.sale_id
        ).filter(SaleItem.sale_id.in_(list(sale_to_week.keys()))).all():
            wk = sale_to_week.get(it_sale_id)
            if wk is None:
                continue
            if it_type == "SERVICE":
                weekly_data[wk]["services"] += float(it_subtotal or 0)
            elif it_type == "STOCK":
                weekly_data[wk]["stock"]    += float(it_subtotal or 0)

    # Sort newest first
    weekly_rows = []
    for monday, vals in sorted(weekly_data.items(), reverse=True):
        sunday = monday + timedelta(days=6)
        weekly_rows.append({
            "monday": monday,
            "sunday": sunday,
            "label":  f"{monday.strftime('%b %d')} – {sunday.strftime('%b %d, %Y')}",
            "iso_week": monday.isocalendar()[1],
            "iso_year": monday.isocalendar()[0],
            "services": vals["services"],
            "stock":    vals["stock"],
            "total":    vals["total"],
            "receipts": vals["receipts"],
        })

    return render_template("portal/admin/reports.html",
                           rows=rows, d_from=d_from, d_to=d_to,
                           total=total, service_total=service_total,
                           stock_total=stock_total, sale_kind=sale_kind,
                           is_imported=is_imported,
                           imported_count=imported_count,
                           imported_total=imported_total,
                           service_breakdown=service_breakdown,
                           weekly_rows=weekly_rows)


# ═══════════════════════ SALES ACCOUNT REPORTS ══════════════════════
# One hub + one export route covering four periods (daily/weekly/monthly/
# yearly) and four formats (csv/xlsx/pdf/docx). The period totals are
# recomputed live from the sales, so they never go stale.
from . import reports as _reports

_VALID_PERIODS = ("daily", "weekly", "monthly", "yearly")
_VALID_FORMATS = ("csv", "xlsx", "pdf", "docx")


@bp.route("/sales-reports")
@login_required
@role_required("admin")
def sales_reports():
    """Hub page: pick a period, see it on screen, print or export it."""
    from datetime import date as _d, timedelta
    period = request.args.get("period", "daily")
    if period not in _VALID_PERIODS:
        period = "daily"
    d_from = request.args.get("from") or ""
    d_to   = request.args.get("to") or ""
    rows = _reports.aggregate(period, d_from or None, d_to or None)
    headers, data, totals_row = _reports.rows_to_matrix(period, rows)
    grand = _reports.totals(rows)
    return render_template("portal/admin/sales_reports.html",
                           period=period, rows=rows, headers=headers,
                           data=data, totals_row=totals_row, grand=grand,
                           d_from=d_from, d_to=d_to,
                           periods=_VALID_PERIODS,
                           title=_reports.PERIOD_TITLES[period])


@bp.route("/sales-reports/<period>/export.<fmt>")
@login_required
@role_required("admin")
def sales_report_export(period, fmt):
    """Download one period's report as csv / xlsx / pdf / docx."""
    if period not in _VALID_PERIODS:
        abort(404)
    if fmt not in _VALID_FORMATS:
        abort(404)
    d_from = request.args.get("from") or None
    d_to   = request.args.get("to") or None
    rows = _reports.aggregate(period, d_from, d_to)
    try:
        resp = _reports.build_report(period, rows, fmt, d_from, d_to,
                                     by=current_user.full_name)
    except ImportError as e:
        # reportlab / python-docx missing — tell the admin plainly
        flash(f"Cannot build {fmt.upper()} — a library is missing on the "
              f"server ({e}). Excel and CSV still work.", "danger")
        return redirect(url_for("portal_admin.sales_reports",
                                period=period, **{"from": d_from or "", "to": d_to or ""}))
    audit("REPORT_EXPORT", f"period={period} fmt={fmt}")
    return resp


# ═══════════════════════════════ PARTNERSHIP ════════════════════════
def _compute_split(net_profit, partners, owner_pct=50.0,
                   reinvest_pct=0.0, owner_capital_included=False):
    """Two-stage profit split.

    Stage 1: owner takes `owner_pct`% (default 50%) of the distributable
             profit as the founder share.
    Stage 2: the remaining (100-owner_pct)% is divided among capital
             partners by their capital ratio.

    If `owner_capital_included` is True and one of the partners is flagged
    is_owner with capital > 0, the owner ALSO receives their capital slice
    from the Stage-2 pool (in addition to the founder share).

    Returns a dict with all the numbers, ready to display or save.
    """
    net_profit = float(net_profit or 0)
    reinvest_pct = max(0.0, min(100.0, float(reinvest_pct or 0)))
    owner_pct = max(0.0, min(100.0, float(owner_pct or 0)))

    retained = net_profit * (reinvest_pct / 100.0)
    distributable = net_profit - retained

    owner_founder_share = distributable * (owner_pct / 100.0)
    partner_pool = distributable - owner_founder_share

    # Determine which partners share the Stage-2 pool
    # If owner_capital_included, owner-flagged partners with capital count too
    sharing = []
    for p in partners:
        if p.is_owner and not owner_capital_included:
            continue   # owner's capital does NOT earn from the pool
        if (p.capital or 0) > 0:
            sharing.append(p)

    total_capital = sum((p.capital or 0) for p in sharing)

    rows = []
    for p in sharing:
        ratio = (p.capital / total_capital) if total_capital > 0 else 0
        amount = partner_pool * ratio
        rows.append({
            "id": p.id, "name": p.name, "is_owner": p.is_owner,
            "capital": p.capital or 0,
            "ratio_pct": ratio * 100,
            "amount": amount,
        })

    # The owner's TOTAL = founder share + (their capital slice if included)
    owner_capital_slice = sum(r["amount"] for r in rows if r["is_owner"])
    owner_total = owner_founder_share + owner_capital_slice

    return {
        "net_profit": net_profit,
        "reinvest_pct": reinvest_pct,
        "retained": retained,
        "distributable": distributable,
        "owner_pct": owner_pct,
        "owner_founder_share": owner_founder_share,
        "owner_capital_slice": owner_capital_slice,
        "owner_total": owner_total,
        "owner_capital_included": owner_capital_included,
        "partner_pool": partner_pool,
        "total_capital": total_capital,
        "rows": rows,
        "is_loss": net_profit < 0,
    }


def _net_profit_for_period(d_from, d_to):
    """Compute net profit for a date range from the system:

       net profit = sales revenue
                    − cost of goods sold (if subtract_cogs setting on)
                    − operating expenses
                    − risk set aside for the period

    Operating expenses come from the real Expenses log if any are recorded
    in the range; otherwise it falls back to the fixed daily/monthly estimate.

    Returns a dict with the full breakdown.
    """
    from datetime import date as _d, datetime as _dt

    # Revenue
    rev_q = db.session.query(func.coalesce(func.sum(Sale.total), 0))
    rev_q = rev_q.filter(func.date(Sale.created_at) >= d_from,
                         func.date(Sale.created_at) <= d_to)
    revenue = float(rev_q.scalar() or 0)

    # Cost of goods sold (stock only — services have no cost)
    subtract_cogs = (get_setting("subtract_cogs") or "1") not in ("0", "", "no", "false")
    cogs = 0.0
    if subtract_cogs:
        cogs_q = db.session.query(
            func.coalesce(func.sum(SaleItem.cost_price * SaleItem.qty), 0)
        ).join(Sale, Sale.id == SaleItem.sale_id).filter(
            func.date(Sale.created_at) >= d_from,
            func.date(Sale.created_at) <= d_to,
            SaleItem.item_type == "STOCK",
        )
        cogs = float(cogs_q.scalar() or 0)

    try:
        n_days = (_d.fromisoformat(str(d_to)) - _d.fromisoformat(str(d_from))).days + 1
    except (ValueError, TypeError):
        n_days = 1
    if n_days < 1:
        n_days = 1

    # Operating expenses — prefer the REAL logged expenses for the range
    logged_exp = float(db.session.query(
        func.coalesce(func.sum(Expense.amount), 0)
    ).filter(Expense.spent_on >= d_from, Expense.spent_on <= d_to).scalar() or 0)

    if logged_exp > 0:
        opex = logged_exp
        opex_source = "logged"
    else:
        # Fall back to the fixed estimate
        daily_exp = float(get_setting("daily_expense") or 0)
        monthly_exp = float(get_setting("monthly_expense") or 0)
        if daily_exp > 0:
            opex = daily_exp * n_days
        elif monthly_exp > 0:
            opex = (monthly_exp / 30.0) * n_days
        else:
            opex = 0.0
        opex_source = "estimate"

    # Risk set aside for this period (sum of SET_ASIDE − WITHDRAW within range)
    risk_set = float(db.session.query(
        func.coalesce(func.sum(RiskEntry.amount), 0)
    ).filter(RiskEntry.entry_date >= d_from, RiskEntry.entry_date <= d_to,
             RiskEntry.kind == "SET_ASIDE").scalar() or 0)

    # Net profit BEFORE risk, then after risk (risk affects everyone)
    net_before_risk = revenue - cogs - opex
    net_profit = net_before_risk - risk_set

    return {
        "revenue": revenue, "cogs": cogs, "opex": opex,
        "opex_source": opex_source, "logged_exp": logged_exp,
        "risk": risk_set, "net_before_risk": net_before_risk,
        "net_profit": net_profit, "n_days": n_days,
        "subtract_cogs": subtract_cogs,
    }


@bp.route("/partnership", methods=["GET", "POST"])
@login_required
@role_required("admin")
def partnership():
    from .models import Partner, ProfitShare
    import json as _json
    from datetime import date as _d, datetime as _dt, timedelta

    # Handle the calculation form
    result = None
    form_vals = {
        "net_profit": "", "reinvest_pct": "0", "owner_pct": "50",
        "owner_capital_included": False,
        "period_label": "", "from": "", "to": "",
    }
    if request.method == "POST" and request.form.get("action") == "calculate":
        # Either auto-pull profit from sales, or use manual figure
        source = request.form.get("profit_source", "manual")
        if source == "auto":
            d_from = request.form.get("from") or ""
            d_to   = request.form.get("to") or ""
            q = db.session.query(func.coalesce(func.sum(Sale.total), 0))
            if d_from:
                q = q.filter(func.date(Sale.created_at) >= d_from)
            if d_to:
                q = q.filter(func.date(Sale.created_at) <= d_to)
            gross = float(q.scalar() or 0)
            expenses = float(request.form.get("expenses") or 0)
            net_profit = gross - expenses
            form_vals["from"] = d_from
            form_vals["to"]   = d_to
            form_vals["gross"] = gross
            form_vals["expenses"] = expenses
        else:
            net_profit = float(request.form.get("net_profit") or 0)
        form_vals["net_profit"] = net_profit
        reinvest_pct = float(request.form.get("reinvest_pct") or 0)
        owner_pct    = float(request.form.get("owner_pct") or 50)
        owner_cap_inc = request.form.get("owner_capital_included") == "yes"
        form_vals.update({"reinvest_pct": reinvest_pct, "owner_pct": owner_pct,
                          "owner_capital_included": owner_cap_inc,
                          "period_label": request.form.get("period_label", "")})

        partners = Partner.query.filter_by(active=True).all()
        result = _compute_split(net_profit, partners, owner_pct,
                                reinvest_pct, owner_cap_inc)

        # Save it if requested
        if request.form.get("save_record") == "yes":
            rec = ProfitShare(
                period_label=request.form.get("period_label") or _d.today().strftime("%B %Y"),
                period_from=_d.fromisoformat(form_vals["from"]) if form_vals.get("from") else None,
                period_to=_d.fromisoformat(form_vals["to"]) if form_vals.get("to") else None,
                net_profit=net_profit,
                reinvest_pct=reinvest_pct,
                owner_pct=owner_pct,
                owner_capital_included=owner_cap_inc,
                breakdown_json=_json.dumps(result, default=str),
                created_by=current_user.id,
            )
            db.session.add(rec)
            db.session.commit()
            audit("PROFIT_SHARE_SAVED",
                  f"period={rec.period_label} net={net_profit} "
                  f"owner={result['owner_total']}")
            flash(f"Profit split for '{rec.period_label}' saved to history.",
                  "success")

    partners = Partner.query.order_by(Partner.is_owner.desc(),
                                      Partner.capital.desc()).all()
    active_partners = [p for p in partners if p.active]
    total_capital = sum((p.capital or 0) for p in partners
                        if not p.is_owner or form_vals.get("owner_capital_included"))
    history = ProfitShare.query.order_by(ProfitShare.created_at.desc()).limit(50).all()

    # ── AUTO PERIOD ENTITLEMENTS (today / week / month / year) ──
    today = _d.today()
    week_start  = today - timedelta(days=today.weekday())      # Monday
    month_start = today.replace(day=1)
    year_start  = today.replace(month=1, day=1)

    owner_pct_default = 50.0
    def _period_split(d_from, d_to):
        npd = _net_profit_for_period(d_from, d_to)
        split = _compute_split(npd["net_profit"], active_partners,
                               owner_pct_default, 0.0, False)
        split["np"] = npd
        return split

    periods = {
        "today": _period_split(today, today),
        "week":  _period_split(week_start, today),
        "month": _period_split(month_start, today),
        "year":  _period_split(year_start, today),
    }

    # ── CUSTOM RANGE entitlement (from query string) ──
    custom = None
    cf = request.args.get("cf")   # custom from
    ct = request.args.get("ct")   # custom to
    if cf and ct:
        custom = _period_split(cf, ct)
        custom["from"] = cf
        custom["to"]   = ct

    # Risk fund balance + recent logs
    risk_fund = _risk_fund_balance()
    risk_log = RiskEntry.query.order_by(RiskEntry.entry_date.desc(),
                                        RiskEntry.id.desc()).limit(100).all()
    expenses = Expense.query.order_by(Expense.spent_on.desc(),
                                      Expense.id.desc()).limit(100).all()
    expense_total = float(db.session.query(
        func.coalesce(func.sum(Expense.amount), 0)).scalar() or 0)

    return render_template("portal/admin/partnership.html",
                           partners=partners, total_capital=total_capital,
                           result=result, form_vals=form_vals,
                           history=history,
                           periods=periods, custom=custom,
                           today=today, week_start=week_start,
                           month_start=month_start, year_start=year_start,
                           risk_fund=risk_fund, risk_log=risk_log,
                           expenses=expenses, expense_total=expense_total)


@bp.route("/partnership/partner/new", methods=["POST"])
@login_required
@role_required("admin")
def partner_new():
    from .models import Partner
    from datetime import date as _d
    name = (request.form.get("name") or "").strip()
    if not name:
        flash("Partner name is required.", "warning")
        return redirect(url_for("portal_admin.partnership"))
    jd = request.form.get("joined_date")
    p = Partner(
        name=name,
        capital=float(request.form.get("capital") or 0),
        is_owner=request.form.get("is_owner") == "yes",
        phone=(request.form.get("phone") or "").strip() or None,
        note=(request.form.get("note") or "").strip() or None,
        joined_date=_d.fromisoformat(jd) if jd else None,
        active=True,
    )
    db.session.add(p)
    db.session.commit()
    audit("PARTNER_ADD", f"name={name} capital={p.capital} owner={p.is_owner}")
    flash(f"Partner '{name}' added.", "success")
    return redirect(url_for("portal_admin.partnership"))


@bp.route("/partnership/partner/<int:pid>/edit", methods=["POST"])
@login_required
@role_required("admin")
def partner_edit(pid):
    from .models import Partner
    from datetime import date as _d
    p = db.session.get(Partner, pid) or abort(404)
    p.name = (request.form.get("name") or p.name).strip()
    p.capital = float(request.form.get("capital") or 0)
    p.is_owner = request.form.get("is_owner") == "yes"
    p.phone = (request.form.get("phone") or "").strip() or None
    p.note = (request.form.get("note") or "").strip() or None
    jd = request.form.get("joined_date")
    p.joined_date = _d.fromisoformat(jd) if jd else None
    db.session.commit()
    audit("PARTNER_EDIT", f"id={pid} name={p.name} capital={p.capital}")
    flash(f"Partner '{p.name}' updated.", "success")
    return redirect(url_for("portal_admin.partnership"))


@bp.route("/partnership/partner/<int:pid>/delete", methods=["POST"])
@login_required
@role_required("admin")
def partner_delete(pid):
    from .models import Partner
    p = db.session.get(Partner, pid) or abort(404)
    name = p.name
    db.session.delete(p)
    db.session.commit()
    audit("PARTNER_DELETE", f"name={name}")
    flash(f"Partner '{name}' removed.", "success")
    return redirect(url_for("portal_admin.partnership"))


@bp.route("/partnership/history/<int:rid>/delete", methods=["POST"])
@login_required
@role_required("admin")
def profit_share_delete(rid):
    from .models import ProfitShare
    r = db.session.get(ProfitShare, rid) or abort(404)
    label = r.period_label
    db.session.delete(r)
    db.session.commit()
    audit("PROFIT_SHARE_DELETE", f"period={label}")
    flash(f"Saved split '{label}' deleted.", "success")
    return redirect(url_for("portal_admin.partnership"))


# ─── RISK FUND + EXPENSES ────────────────────────────────────────────
def _risk_fund_balance():
    """Running Risk Fund balance = total set aside − total withdrawn."""
    set_aside = float(db.session.query(
        func.coalesce(func.sum(RiskEntry.amount), 0)
    ).filter(RiskEntry.kind == "SET_ASIDE").scalar() or 0)
    withdrawn = float(db.session.query(
        func.coalesce(func.sum(RiskEntry.amount), 0)
    ).filter(RiskEntry.kind == "WITHDRAW").scalar() or 0)
    return {"set_aside": set_aside, "withdrawn": withdrawn,
            "balance": set_aside - withdrawn}


@bp.route("/risk/set-aside", methods=["POST"])
@login_required
@role_required("admin")
def risk_set_aside():
    from datetime import date as _d
    amt = float(request.form.get("amount") or 0)
    if amt <= 0:
        flash("Enter a risk amount greater than zero.", "warning")
        return redirect(url_for("portal_admin.partnership"))
    ed = request.form.get("entry_date")
    e = RiskEntry(
        entry_date=_d.fromisoformat(ed) if ed else _d.today(),
        kind="SET_ASIDE", amount=amt,
        period_label=(request.form.get("period_label") or "").strip() or None,
        note=(request.form.get("note") or "").strip() or None,
        created_by=current_user.id,
    )
    db.session.add(e)
    db.session.commit()
    audit("RISK_SET_ASIDE", f"amount={amt} period={e.period_label}")
    flash(f"Risk set-aside of {amt:,.2f} recorded. It will be deducted "
          f"before profit-splitting for that date.", "success")
    return redirect(url_for("portal_admin.partnership"))


@bp.route("/risk/withdraw", methods=["POST"])
@login_required
@role_required("admin")
def risk_withdraw():
    from datetime import date as _d
    amt = float(request.form.get("amount") or 0)
    if amt <= 0:
        flash("Enter a withdrawal amount greater than zero.", "warning")
        return redirect(url_for("portal_admin.partnership"))
    bal = _risk_fund_balance()["balance"]
    if amt > bal:
        flash(f"Cannot withdraw {amt:,.2f} — Risk Fund balance is only "
              f"{bal:,.2f}.", "warning")
        return redirect(url_for("portal_admin.partnership"))
    ed = request.form.get("entry_date")
    e = RiskEntry(
        entry_date=_d.fromisoformat(ed) if ed else _d.today(),
        kind="WITHDRAW", amount=amt,
        period_label=(request.form.get("period_label") or "").strip() or None,
        note=(request.form.get("note") or "").strip() or None,
        created_by=current_user.id,
    )
    db.session.add(e)
    db.session.commit()
    audit("RISK_WITHDRAW", f"amount={amt} note={e.note}")
    flash(f"Withdrawal of {amt:,.2f} from the Risk Fund recorded.", "success")
    return redirect(url_for("portal_admin.partnership"))


@bp.route("/risk/<int:rid>/delete", methods=["POST"])
@login_required
@role_required("admin")
def risk_delete(rid):
    e = db.session.get(RiskEntry, rid) or abort(404)
    db.session.delete(e)
    db.session.commit()
    audit("RISK_DELETE", f"id={rid}")
    flash("Risk entry deleted.", "success")
    return redirect(url_for("portal_admin.partnership"))


@bp.route("/expense/new", methods=["POST"])
@login_required
@role_required("admin")
def expense_new():
    from datetime import date as _d
    amt = float(request.form.get("amount") or 0)
    if amt <= 0:
        flash("Enter an expense amount greater than zero.", "warning")
        return redirect(url_for("portal_admin.partnership"))
    sd = request.form.get("spent_on")
    e = Expense(
        spent_on=_d.fromisoformat(sd) if sd else _d.today(),
        category=(request.form.get("category") or "Other").strip(),
        amount=amt,
        note=(request.form.get("note") or "").strip() or None,
        created_by=current_user.id,
    )
    db.session.add(e)
    db.session.commit()
    audit("EXPENSE_ADD", f"amount={amt} cat={e.category}")
    flash(f"Expense of {amt:,.2f} ({e.category}) recorded.", "success")
    return redirect(url_for("portal_admin.partnership"))


@bp.route("/expense/<int:eid>/delete", methods=["POST"])
@login_required
@role_required("admin")
def expense_delete(eid):
    e = db.session.get(Expense, eid) or abort(404)
    db.session.delete(e)
    db.session.commit()
    audit("EXPENSE_DELETE", f"id={eid}")
    flash("Expense deleted.", "success")
    return redirect(url_for("portal_admin.partnership"))


# ─── PARTNERSHIP REPORT EXPORT (PDF / Excel / Word) ──────────────────
def _build_partnership_report(sections, mode, cf=None, ct=None):
    """Assemble all the data needed for an export.

    sections: set of which parts to include —
              {'capital','gross','expenses','net','entitlements','method'}
    mode:     'all4'  → today/week/month/year, OR
              'range' → a single custom range (cf..ct)
    Returns a dict consumed by each format writer.
    """
    from .models import Partner
    from datetime import date as _d, timedelta

    partners = Partner.query.order_by(Partner.is_owner.desc(),
                                      Partner.capital.desc()).all()
    active = [p for p in partners if p.active]

    today = _d.today()
    week_start  = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)
    year_start  = today.replace(month=1, day=1)

    def block(label, d_from, d_to):
        npd = _net_profit_for_period(d_from, d_to)
        split = _compute_split(npd["net_profit"], active, 50.0, 0.0, False)
        return {"label": label, "from": str(d_from), "to": str(d_to),
                "np": npd, "split": split}

    if mode == "range" and cf and ct:
        blocks = [block(f"{cf} to {ct}", cf, ct)]
    else:
        blocks = [
            block("Today",      today,       today),
            block("This Week",  week_start,  today),
            block("This Month", month_start, today),
            block("This Year",  year_start,  today),
        ]

    total_capital = sum((p.capital or 0) for p in active if not p.is_owner)

    return {
        "sections": sections,
        "partners": partners,
        "active": active,
        "total_capital": total_capital,
        "blocks": blocks,
        "clinic_name":    get_setting("clinic_name") or current_app.config.get("PORTAL_CLINIC_NAME", ""),
        "clinic_address": get_setting("clinic_address") or current_app.config.get("PORTAL_CLINIC_ADDRESS", ""),
        "clinic_phone":   get_setting("clinic_phone") or current_app.config.get("PORTAL_CLINIC_PHONE", ""),
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "by": current_user.full_name if current_user.is_authenticated else "",
    }


def _money_str(v):
    """Format a number with the configured currency symbol."""
    sym = get_setting("currency_symbol") or "₦"
    try:
        return f"{sym}{float(v):,.2f}"
    except (ValueError, TypeError):
        return f"{sym}0.00"


@bp.route("/partnership/export/<fmt>")
@login_required
@role_required("admin")
def partnership_export(fmt):
    # Which sections did the user tick?
    wanted = request.args.get("sections", "")
    sections = set(s for s in wanted.split(",") if s) or {
        "capital", "gross", "expenses", "net", "entitlements", "method"}
    mode = request.args.get("mode", "all4")
    cf = request.args.get("cf")
    ct = request.args.get("ct")
    data = _build_partnership_report(sections, mode, cf, ct)

    if fmt == "xlsx":
        return _partnership_xlsx(data)
    elif fmt == "pdf":
        return _partnership_pdf(data)
    elif fmt == "docx":
        return _partnership_docx(data)
    flash("Unknown export format.", "danger")
    return redirect(url_for("portal_admin.partnership"))


def _partnership_xlsx(data):
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from flask import send_file

    wb = Workbook()
    ws = wb.active
    ws.title = "Partnership Report"

    bold = Font(bold=True)
    big  = Font(bold=True, size=14)
    gold = PatternFill("solid", fgColor="C9A227")
    navy = PatternFill("solid", fgColor="1A2236")
    white_bold = Font(bold=True, color="FFFFFF")
    center = Alignment(horizontal="center")
    right  = Alignment(horizontal="right")

    r = 1
    ws.cell(r, 1, data["clinic_name"]).font = big; r += 1
    if data["clinic_address"]:
        ws.cell(r, 1, data["clinic_address"]); r += 1
    if data["clinic_phone"]:
        ws.cell(r, 1, "Tel: " + data["clinic_phone"]); r += 1
    ws.cell(r, 1, "PARTNERSHIP & PROFIT-SHARING REPORT").font = bold; r += 1
    ws.cell(r, 1, f"Generated: {data['generated']} by {data['by']}"); r += 2

    # Capital section
    if "capital" in data["sections"]:
        c = ws.cell(r, 1, "CAPITAL CONTRIBUTIONS"); c.font = white_bold; c.fill = navy; r += 1
        for col, h in enumerate(["Partner", "Role", "Capital", "Ratio %"], 1):
            cell = ws.cell(r, col, h); cell.font = bold; cell.fill = gold
        r += 1
        for p in data["active"]:
            ratio = (p.capital / data["total_capital"] * 100) if (data["total_capital"] and not p.is_owner) else 0
            ws.cell(r, 1, p.name)
            ws.cell(r, 2, "OWNER" if p.is_owner else "Partner")
            ws.cell(r, 3, round(p.capital or 0, 2)).alignment = right
            ws.cell(r, 4, f"{ratio:.1f}%").alignment = right
            r += 1
        ws.cell(r, 1, "Total partner capital").font = bold
        ws.cell(r, 3, round(data["total_capital"], 2)).font = bold
        r += 2

    # Per-period blocks
    for blk in data["blocks"]:
        np = blk["np"]; sp = blk["split"]
        c = ws.cell(r, 1, f"PERIOD: {blk['label']}  ({blk['from']} → {blk['to']})")
        c.font = white_bold; c.fill = navy; r += 1
        if "gross" in data["sections"]:
            ws.cell(r, 1, "Gross sales revenue"); ws.cell(r, 3, round(np["revenue"], 2)).alignment = right; r += 1
        if "expenses" in data["sections"]:
            if np["subtract_cogs"]:
                ws.cell(r, 1, "Less: Cost of goods sold"); ws.cell(r, 3, round(-np["cogs"], 2)).alignment = right; r += 1
            ws.cell(r, 1, f"Less: Operating expenses ({np['n_days']} days)")
            ws.cell(r, 3, round(-np["opex"], 2)).alignment = right; r += 1
            if np.get("risk", 0) > 0:
                ws.cell(r, 1, "Less: Risk set aside")
                ws.cell(r, 3, round(-np["risk"], 2)).alignment = right; r += 1
        if "net" in data["sections"]:
            label = "NET LOSS" if sp["is_loss"] else "NET PROFIT"
            cc = ws.cell(r, 1, label); cc.font = bold
            cn = ws.cell(r, 3, round(sp["net_profit"], 2)); cn.font = bold; cn.alignment = right
            r += 1
        if "entitlements" in data["sections"]:
            ws.cell(r, 1, ("LOSS SHARE" if sp["is_loss"] else "ENTITLEMENT")).font = bold; r += 1
            ws.cell(r, 1, "Owner (founder 50%)")
            ws.cell(r, 3, round(sp["owner_total"], 2)).alignment = right; r += 1
            for row in sp["rows"]:
                if row["is_owner"]:
                    continue
                ws.cell(r, 1, f"  {row['name']} ({row['ratio_pct']:.1f}%)")
                ws.cell(r, 3, round(row["amount"], 2)).alignment = right
                r += 1
        r += 1

    if "method" in data["sections"]:
        c = ws.cell(r, 1, "HOW THE SPLIT WORKS"); c.font = white_bold; c.fill = navy; r += 1
        for line in [
            "Stage 1: Owner takes 50% of net profit as founder share.",
            "Stage 2: Remaining 50% shared among partners by capital ratio.",
            "Formula: Partner share = (their capital / total capital) x (50% of net profit).",
            "Losses are shared the same way unless agreed otherwise in writing.",
        ]:
            ws.cell(r, 1, line); r += 1

    for col in "ABCD":
        ws.column_dimensions[col].width = 32 if col == "A" else 16

    buf = io.BytesIO()
    wb.save(buf); buf.seek(0)
    return send_file(buf, as_attachment=True,
        download_name=f"partnership_report_{date.today().isoformat()}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def _partnership_docx(data):
    import io
    from docx import Document
    from docx.shared import Pt, RGBColor, Inches
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from flask import send_file

    doc = Document()

    # Letterhead
    h = doc.add_paragraph(); h.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = h.add_run(data["clinic_name"]); run.bold = True; run.font.size = Pt(18)
    if data["clinic_address"]:
        p = doc.add_paragraph(data["clinic_address"]); p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    if data["clinic_phone"]:
        p = doc.add_paragraph("Tel: " + data["clinic_phone"]); p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    t = doc.add_paragraph(); t.alignment = WD_ALIGN_PARAGRAPH.CENTER
    tr = t.add_run("PARTNERSHIP & PROFIT-SHARING REPORT"); tr.bold = True; tr.font.size = Pt(14)
    doc.add_paragraph(f"Generated: {data['generated']} by {data['by']}").alignment = WD_ALIGN_PARAGRAPH.CENTER
    doc.add_paragraph("")

    # Capital
    if "capital" in data["sections"]:
        doc.add_heading("Capital Contributions", level=1)
        tbl = doc.add_table(rows=1, cols=4); tbl.style = "Light Grid Accent 1"
        hdr = tbl.rows[0].cells
        hdr[0].text = "Partner"; hdr[1].text = "Role"
        hdr[2].text = "Capital"; hdr[3].text = "Ratio %"
        for p in data["active"]:
            ratio = (p.capital / data["total_capital"] * 100) if (data["total_capital"] and not p.is_owner) else 0
            row = tbl.add_row().cells
            row[0].text = p.name
            row[1].text = "OWNER" if p.is_owner else "Partner"
            row[2].text = _money_str(p.capital)
            row[3].text = f"{ratio:.1f}%"
        rr = tbl.add_row().cells
        rr[0].text = "Total partner capital"; rr[2].text = _money_str(data["total_capital"])
        doc.add_paragraph("")

    # Periods
    for blk in data["blocks"]:
        np = blk["np"]; sp = blk["split"]
        doc.add_heading(f"Period: {blk['label']} ({blk['from']} → {blk['to']})", level=1)
        if "gross" in data["sections"]:
            doc.add_paragraph(f"Gross sales revenue: {_money_str(np['revenue'])}")
        if "expenses" in data["sections"]:
            if np["subtract_cogs"]:
                doc.add_paragraph(f"Less cost of goods sold: {_money_str(np['cogs'])}")
            doc.add_paragraph(f"Less operating expenses ({np['n_days']} days): {_money_str(np['opex'])}")
            if np.get("risk", 0) > 0:
                doc.add_paragraph(f"Less risk set aside: {_money_str(np['risk'])}")
        if "net" in data["sections"]:
            label = "NET LOSS" if sp["is_loss"] else "NET PROFIT"
            pp = doc.add_paragraph(); rn = pp.add_run(f"{label}: {_money_str(sp['net_profit'])}"); rn.bold = True
        if "entitlements" in data["sections"]:
            doc.add_paragraph(("Loss share:" if sp["is_loss"] else "Entitlement:"))
            tbl = doc.add_table(rows=1, cols=3); tbl.style = "Light Grid Accent 1"
            hc = tbl.rows[0].cells
            hc[0].text = "Who"; hc[1].text = "Ratio"; hc[2].text = ("Loss" if sp["is_loss"] else "Amount")
            ow = tbl.add_row().cells
            ow[0].text = "Owner (founder 50%)"; ow[1].text = "—"; ow[2].text = _money_str(sp["owner_total"])
            for row in sp["rows"]:
                if row["is_owner"]:
                    continue
                rc = tbl.add_row().cells
                rc[0].text = row["name"]
                rc[1].text = f"{row['ratio_pct']:.1f}%"
                rc[2].text = _money_str(row["amount"])
        doc.add_paragraph("")

    if "method" in data["sections"]:
        doc.add_heading("How the split works", level=1)
        for line in [
            "Stage 1: Owner takes 50% of net profit as the founder/owner share.",
            "Stage 2: The remaining 50% is divided among partners by their capital ratio.",
            "Formula: Partner share = (their capital ÷ total partner capital) × (50% of net profit).",
            "Losses are shared the same way unless agreed otherwise in writing.",
        ]:
            doc.add_paragraph(line, style="List Bullet")

    # Signature lines
    doc.add_paragraph("")
    doc.add_heading("Agreed and signed", level=1)
    sig = doc.add_table(rows=1, cols=2)
    sig.rows[0].cells[0].text = "Owner: ____________________\nDate: __________"
    sig.rows[0].cells[1].text = "Witness: ____________________\nDate: __________"
    for p in data["active"]:
        if p.is_owner:
            continue
        doc.add_paragraph(f"{p.name}: ____________________   Date: __________")

    buf = io.BytesIO()
    doc.save(buf); buf.seek(0)
    return send_file(buf, as_attachment=True,
        download_name=f"partnership_report_{date.today().isoformat()}.docx",
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document")


def _partnership_pdf(data):
    import io
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer,
                                    Table, TableStyle)
    from flask import send_file

    buf = io.BytesIO()
    docp = SimpleDocTemplate(buf, pagesize=A4,
                             topMargin=18*mm, bottomMargin=18*mm,
                             leftMargin=16*mm, rightMargin=16*mm)
    styles = getSampleStyleSheet()
    h_center = ParagraphStyle("hc", parent=styles["Title"], alignment=1, fontSize=18)
    sub = ParagraphStyle("sub", parent=styles["Normal"], alignment=1, fontSize=10)
    sect = ParagraphStyle("sect", parent=styles["Heading2"],
                          textColor=colors.HexColor("#1A2236"))
    elems = []

    elems.append(Paragraph(data["clinic_name"], h_center))
    if data["clinic_address"]:
        elems.append(Paragraph(data["clinic_address"], sub))
    if data["clinic_phone"]:
        elems.append(Paragraph("Tel: " + data["clinic_phone"], sub))
    elems.append(Spacer(1, 6))
    elems.append(Paragraph("PARTNERSHIP &amp; PROFIT-SHARING REPORT", sub))
    elems.append(Paragraph(f"Generated: {data['generated']} by {data['by']}", sub))
    elems.append(Spacer(1, 12))

    def styled(tbl_data, money_cols=()):
        t = Table(tbl_data, hAlign="LEFT", colWidths=None)
        st = [
            ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#C9A227")),
            ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
            ("GRID", (0,0), (-1,-1), 0.5, colors.grey),
            ("FONTSIZE", (0,0), (-1,-1), 9),
            ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
        ]
        t.setStyle(TableStyle(st))
        return t

    if "capital" in data["sections"]:
        elems.append(Paragraph("Capital Contributions", sect))
        rows = [["Partner", "Role", "Capital", "Ratio %"]]
        for p in data["active"]:
            ratio = (p.capital / data["total_capital"] * 100) if (data["total_capital"] and not p.is_owner) else 0
            rows.append([p.name, "OWNER" if p.is_owner else "Partner",
                         _money_str(p.capital), f"{ratio:.1f}%"])
        rows.append(["Total partner capital", "", _money_str(data["total_capital"]), ""])
        elems.append(styled(rows)); elems.append(Spacer(1, 10))

    for blk in data["blocks"]:
        np = blk["np"]; sp = blk["split"]
        elems.append(Paragraph(f"Period: {blk['label']} ({blk['from']} &rarr; {blk['to']})", sect))
        summary = []
        if "gross" in data["sections"]:
            summary.append(["Gross sales revenue", _money_str(np["revenue"])])
        if "expenses" in data["sections"]:
            if np["subtract_cogs"]:
                summary.append(["Less: Cost of goods sold", "-" + _money_str(np["cogs"])])
            summary.append([f"Less: Operating expenses ({np['n_days']}d)", "-" + _money_str(np["opex"])])
            if np.get("risk", 0) > 0:
                summary.append(["Less: Risk set aside", "-" + _money_str(np["risk"])])
        if "net" in data["sections"]:
            summary.append([("NET LOSS" if sp["is_loss"] else "NET PROFIT"),
                            _money_str(sp["net_profit"])])
        if summary:
            t = Table([["Item", "Amount"]] + summary)
            t.setStyle(TableStyle([
                ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#1A2236")),
                ("TEXTCOLOR", (0,0), (-1,0), colors.white),
                ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
                ("GRID", (0,0), (-1,-1), 0.5, colors.grey),
                ("FONTSIZE", (0,0), (-1,-1), 9),
                ("ALIGN", (1,0), (1,-1), "RIGHT"),
            ]))
            elems.append(t); elems.append(Spacer(1, 6))
        if "entitlements" in data["sections"]:
            er = [["Who", "Ratio", ("Loss" if sp["is_loss"] else "Amount")]]
            er.append(["Owner (founder 50%)", "—", _money_str(sp["owner_total"])])
            for row in sp["rows"]:
                if row["is_owner"]:
                    continue
                er.append([row["name"], f"{row['ratio_pct']:.1f}%", _money_str(row["amount"])])
            t = Table(er)
            t.setStyle(TableStyle([
                ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#C9A227")),
                ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
                ("GRID", (0,0), (-1,-1), 0.5, colors.grey),
                ("FONTSIZE", (0,0), (-1,-1), 9),
                ("ALIGN", (2,0), (2,-1), "RIGHT"),
            ]))
            elems.append(t)
        elems.append(Spacer(1, 12))

    if "method" in data["sections"]:
        elems.append(Paragraph("How the split works", sect))
        for line in [
            "Stage 1: Owner takes 50% of net profit as the founder/owner share.",
            "Stage 2: The remaining 50% is divided among partners by capital ratio.",
            "Formula: Partner share = (their capital / total capital) x (50% of net profit).",
            "Losses are shared the same way unless agreed otherwise in writing.",
        ]:
            elems.append(Paragraph("• " + line, styles["Normal"]))
        elems.append(Spacer(1, 16))

    # Signature lines
    elems.append(Paragraph("Agreed and signed", sect))
    sig_rows = [["Owner: ____________________", "Date: __________"]]
    for p in data["active"]:
        if p.is_owner:
            continue
        sig_rows.append([f"{p.name}: ____________________", "Date: __________"])
    st = Table(sig_rows, colWidths=[110*mm, 60*mm])
    st.setStyle(TableStyle([("FONTSIZE", (0,0), (-1,-1), 10),
                            ("TOPPADDING", (0,0), (-1,-1), 10)]))
    elems.append(st)

    docp.build(elems)
    buf.seek(0)
    return send_file(buf, as_attachment=True,
        download_name=f"partnership_report_{date.today().isoformat()}.pdf",
        mimetype="application/pdf")


# ═══════════════════════════════ SETTINGS ════════════════════════════
# (key, label, kind) — kind: "text" | "textarea" | "money" | "number"
SETTING_KEYS = [
    ("clinic_name",      "Clinic / Business name",          "text"),
    ("clinic_tagline",   "Tagline / sub-title",             "text"),
    ("clinic_address",   "Address",                         "textarea"),
    ("clinic_phone",     "Phone number(s)",                 "text"),
    ("clinic_email",     "Email",                           "text"),
    ("clinic_website",   "Website",                         "text"),
    ("currency_symbol",  "Currency symbol",                 "text"),
    ("registration_fee", "Default registration fee",        "money"),
    ("consultation_fee", "Default consultation fee",        "money"),
    ("vat_percent",      "VAT / tax (%) — 0 to disable",    "number"),
    ("receipt_header",   "Receipt header line",             "text"),
    ("receipt_footer",   "Receipt footer (thank-you)",      "textarea"),
    ("receipt_motto",    "Receipt motto (replaces 'Powered by')", "text"),
    ("daily_expense",    "Fixed expenses per DAY (rent, salaries, etc.)", "money"),
    ("monthly_expense",  "Fixed expenses per MONTH (alternative to daily)", "money"),
    ("subtract_cogs",    "Subtract cost-of-goods from profit? (1=yes, 0=no)", "number"),
    # Email sending (for password-reset emails). Enter these once to turn on
    # the "Reset by email" option. For Gmail, use an App Password, host
    # smtp.gmail.com, port 587, SSL 0.
    ("smtp_host",        "Email server (SMTP host) e.g. smtp.gmail.com", "text"),
    ("smtp_port",        "Email port (587 normal, 465 for SSL)",         "text"),
    ("smtp_user",        "Sending email address",                        "text"),
    ("smtp_password",    "Sending email app password",                   "text"),
    ("smtp_ssl",         "Use SSL? (1 for port 465, otherwise 0)",       "text"),
    ("mail_from",        "From address shown (leave blank to use the sending email)", "text"),
    ("hub_url",          "Wi-Fi hub PC address for offline sharing, e.g. http://192.168.1.20:5000/portal/ (leave blank if not used)", "text"),
]

ALLOWED_LOGO_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


# ─── ASSIGN LEGACY (AJOSE) SALES TO CASHIERS ─────────────────────────
@bp.route("/assign-legacy-sales", methods=["GET", "POST"])
@login_required
@role_required("admin")
def assign_legacy_sales():
    """Bulk re-assign imported AJOSE sales (which have legacy_cashier_name
    but no cashier_id) to specific user accounts."""
    if request.method == "POST":
        # Form sends pairs: legacy_<name>=<user_id>
        cashier_users = StaffUser.query.filter(
            StaffUser.active == True,
            StaffUser.role.in_(("cashier", "admin", "nurse"))
        ).all()
        valid_uids = {u.id for u in cashier_users}
        assigned_count = 0
        for key, value in request.form.items():
            if not key.startswith("legacy_") or not value:
                continue
            legacy_name = key[len("legacy_"):]
            try:
                uid = int(value)
            except ValueError:
                continue
            if uid not in valid_uids:
                continue
            n = Sale.query.filter(
                Sale.cashier_id.is_(None),
                Sale.legacy_cashier_name == legacy_name,
            ).update({Sale.cashier_id: uid}, synchronize_session=False)
            if n:
                assigned_count += n
                audit("ASSIGN_LEGACY_SALES",
                      f"legacy={legacy_name} → uid={uid} count={n}")
        try:
            db.session.commit()
            flash(f"Assigned {assigned_count} legacy sales to selected cashiers.",
                  "success")
        except Exception as e:
            db.session.rollback()
            flash(f"Could not save: {e}", "danger")
        return redirect(url_for("portal_admin.assign_legacy_sales"))

    # GET: list legacy names with counts + totals
    groups = db.session.query(
        Sale.legacy_cashier_name,
        func.count(Sale.id),
        func.coalesce(func.sum(Sale.total), 0),
        func.min(Sale.created_at),
        func.max(Sale.created_at),
    ).filter(
        Sale.cashier_id.is_(None),
        Sale.legacy_cashier_name.isnot(None),
        Sale.legacy_cashier_name != "",
    ).group_by(Sale.legacy_cashier_name).order_by(
        func.count(Sale.id).desc()
    ).all()

    # Also count un-named legacy sales (no cashier_id AND no legacy name)
    unnamed = Sale.query.filter(
        Sale.cashier_id.is_(None),
        db.or_(Sale.legacy_cashier_name.is_(None),
               Sale.legacy_cashier_name == "")
    ).count()

    users = StaffUser.query.filter(
        StaffUser.active == True,
        StaffUser.role.in_(("cashier", "admin", "nurse"))
    ).order_by(StaffUser.role, StaffUser.full_name).all()

    return render_template("portal/admin/assign_legacy_sales.html",
                           groups=groups, unnamed=unnamed, users=users)


@bp.route("/assign-legacy-sales/all-to/<int:uid>", methods=["POST"])
@login_required
@role_required("admin")
def assign_all_legacy_to(uid):
    """Quick-assign EVERY un-owned legacy sale to one user (e.g. ajose_legacy)."""
    user = db.session.get(StaffUser, uid)
    if not user:
        flash("User not found.", "danger")
        return redirect(url_for("portal_admin.assign_legacy_sales"))
    n = Sale.query.filter(Sale.cashier_id.is_(None)).update(
        {Sale.cashier_id: uid}, synchronize_session=False)
    db.session.commit()
    audit("ASSIGN_ALL_LEGACY", f"to_uid={uid} count={n}")
    flash(f"Assigned {n} legacy sales to {user.full_name}.", "success")
    return redirect(url_for("portal_admin.assign_legacy_sales"))


# ── Settings entry gate ─────────────────────────────────────────────
# Opening Settings asks for a separate gate password EVERY time, even for
# the admin. Default is "Pasyplenty"; it can be changed later via the
# "settings_gate_password" setting without touching code.
SETTINGS_GATE_DEFAULT = "Easyplenty"


def _settings_gate_password():
    return get_setting("settings_gate_password", "") or SETTINGS_GATE_DEFAULT


@bp.route("/settings/unlock", methods=["POST"])
@login_required
@role_required("admin")
def settings_unlock():
    """Check the gate password. On success, open Settings for this ONE visit."""
    from flask import session
    import secrets
    entered = (request.form.get("gate_password") or "").strip()
    if entered == _settings_gate_password():
        # one-shot pass to open the page; and a save-token the open form
        # echoes back, so saving re-authorises without re-typing or exposing
        # the password in the page source.
        session["settings_gate_ok"] = True
        session["settings_save_token"] = secrets.token_urlsafe(16)
        audit("SETTINGS_UNLOCK")
        return redirect(url_for("portal_admin.settings"))
    audit("SETTINGS_UNLOCK_FAIL")
    flash("Wrong settings password.", "danger")
    return render_template("portal/admin/settings_gate.html")


@bp.route("/settings/test-email", methods=["POST"])
@login_required
@role_required("admin")
def settings_test_email():
    """Send a test email to confirm the Gmail / SMTP settings are working."""
    from . import mailer
    to_addr = (request.form.get("test_to") or getattr(current_user, "email", "") or "").strip()
    if not to_addr:
        flash("Enter an email address to send the test to.", "warning")
        return redirect(url_for("portal_admin.settings"))
    if not mailer.smtp_configured():
        flash("Fill in the Email fields (sending address and app password) and save first.", "warning")
        return redirect(url_for("portal_admin.settings"))
    try:
        mailer.send_email(
            to_addr,
            "AJOSE Herbal Care — test email",
            "This is a test email from your Ajose health App. "
            "If you received this, password-reset emails are working.")
        flash(f"Test email sent to {to_addr}. Check the inbox (and spam).", "success")
    except Exception as e:
        flash(f"Could not send: {e}. Check the sending address and the Gmail "
              f"App Password, then try again.", "danger")
    return redirect(url_for("portal_admin.settings"))


@bp.route("/settings", methods=["GET", "POST"])
@login_required
@role_required("admin")
def settings():
    from flask import session
    # Gate: opening the Settings page requires the password EVERY time.
    # - A Save (POST) re-sends the password as a hidden field, so it is
    #   re-checked on every save and never relies on a remembered flag.
    # - Opening the page (GET) needs a one-shot pass granted by the unlock
    #   step; it is consumed on arrival, so leaving and returning re-prompts.
    if request.method == "POST":
        # Save is allowed only from a form opened after a correct unlock:
        # it must echo the save-token we put in the session at unlock time.
        token = session.get("settings_save_token")
        if not token or request.form.get("save_token") != token:
            audit("SETTINGS_SAVE_DENIED")
            flash("Please open Settings with the password before saving.", "danger")
            return render_template("portal/admin/settings_gate.html")
        # 1. Save text fields
        for k, _label, _kind in SETTING_KEYS:
            set_setting(k, (request.form.get(k) or "").strip())

        # 2. Logo upload (optional)
        logo = request.files.get("logo")
        if logo and logo.filename:
            from pathlib import Path
            from werkzeug.utils import secure_filename
            ext = Path(secure_filename(logo.filename)).suffix.lower()
            if ext not in ALLOWED_LOGO_EXT:
                flash(f"Logo must be one of {', '.join(sorted(ALLOWED_LOGO_EXT))}.",
                      "warning")
                return redirect(url_for("portal_admin.settings"))
            from flask import current_app
            uploads = Path(current_app.config["PORTAL_UPLOADS_DIR"])
            uploads.mkdir(parents=True, exist_ok=True)
            fname = f"logo{ext}"
            # Remove other-extension logos so the new one wins
            for old in uploads.glob("logo.*"):
                if old.name != fname:
                    try:
                        old.unlink()
                    except OSError:
                        pass
            logo.save(uploads / fname)
            set_setting("logo_filename", fname)
            # Mark this as the admin's own logo so an app update never
            # replaces it with the built-in one.
            set_setting("logo_custom", "1")
            # Drop the old watermark so it rebuilds from the new logo.
            try:
                (uploads / "logo_watermark.png").unlink()
            except OSError:
                pass

        # 3. Optional: clear logo (go back to the built-in logo)
        if request.form.get("clear_logo") == "yes":
            from pathlib import Path
            from flask import current_app
            uploads = Path(current_app.config["PORTAL_UPLOADS_DIR"])
            for old in uploads.glob("logo.*"):
                try:
                    old.unlink()
                except OSError:
                    pass
            set_setting("logo_filename", "")
            # Allow the built-in logo to be re-installed on next start.
            set_setting("logo_custom", "")
            set_setting("logo_src_version", "")

        audit("SETTINGS_UPDATE")
        flash("Settings saved.", "success")
        # Grant a one-shot pass so the redirect back to the page shows it
        # once more (the admin is mid-session); leaving still re-prompts.
        session["settings_gate_ok"] = True
        return redirect(url_for("portal_admin.settings"))

    # GET: require the one-shot pass, and consume it immediately.
    if not session.pop("settings_gate_ok", False):
        return render_template("portal/admin/settings_gate.html")

    values = {k: get_setting(k, "") for k, _l, _t in SETTING_KEYS}
    logo_filename = get_setting("logo_filename", "")
    # The open form carries a one-time save-token (not the password), so
    # Save re-authorises without exposing the password in the page source.
    return render_template("portal/admin/settings.html",
                           keys=SETTING_KEYS, values=values,
                           logo_filename=logo_filename,
                           save_token=session.get("settings_save_token", ""))


# ═══════════════════════════════ BACKUP / RESTORE ════════════════════
BACKUP_TABLES = [
    StaffUser, Patient, Visit, Vital, Prescription, Stock, Service,
    Sale, SaleItem, Setting, Message, AuditLog, Partner, ProfitShare,
    Expense, RiskEntry, ParkedCart, TestRecord, ParkedCase, SaleReturn, ReturnItem,
]


def _row_to_dict(row):
    out = {}
    for col in row.__table__.columns:
        v = getattr(row, col.name)
        # Never put file bytes in the JSON backup. The actual files (scans) are
        # kept and backed up separately in the folder / Drive, so the backup
        # stays small and holds only records.
        if isinstance(v, (bytes, bytearray, memoryview)):
            continue
        if isinstance(v, (datetime, date)):
            v = v.isoformat()
        out[col.name] = v
    return out


def build_backup_payload(by="auto"):
    """The full backup object (records only; file bytes excluded)."""
    payload = {"_meta": {"format": "easyplenty-pos-backup", "version": 1,
                         "created_at": datetime.utcnow().isoformat(), "by": by}}
    for m in BACKUP_TABLES:
        payload[m.__tablename__] = [_row_to_dict(r) for r in m.query.all()]
    return payload


def _write_backup_copies(body, fname):
    """Save a backup to the device Backups folder and, online, to Google Drive."""
    try:
        bdir = current_app.config.get("PORTAL_BACKUP_DIR")
        if bdir:
            from pathlib import Path
            Path(bdir).mkdir(parents=True, exist_ok=True)
            (Path(bdir) / fname).write_text(body, encoding="utf-8")
    except Exception:
        pass
    try:
        uri = str(current_app.config.get("SQLALCHEMY_DATABASE_URI", ""))
        if uri.startswith("postgresql"):
            from .cloud import cloud_save_file, cloud_configured
            if cloud_configured():
                cloud_save_file(fname, "application/json", body.encode("utf-8"),
                                folder="AJOSE Backups")
    except Exception:
        pass


def _auto_backup_due():
    """Cheap check: is today's automatic backup still pending?"""
    try:
        from .utils import get_setting
        from datetime import date as _date
        return get_setting("auto_backup_date", "") != _date.today().isoformat()
    except Exception:
        return False


def maybe_auto_backup():
    """Once a day, with no one tapping anything, save a backup to the folder and
    (online) to Drive. Guarded by a per-day setting so it runs only once a day."""
    try:
        from .utils import get_setting, set_setting
        today = date.today().isoformat()
        if get_setting("auto_backup_date", "") == today:
            return
        body = json.dumps(build_backup_payload(by="auto-daily"), indent=2, default=str)
        fname = f"easyplenty_backup_{today}_{datetime.now().strftime('%H%M')}.json"
        _write_backup_copies(body, fname)
        set_setting("auto_backup_date", today)
        db.session.commit()
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass


@bp.route("/backup-restore")
@login_required
@role_required("admin")
def backup_restore():
    counts = {}
    for m in BACKUP_TABLES:
        counts[m.__tablename__] = (
            db.session.query(func.count(m.__mapper__.primary_key[0])).scalar() or 0
        )
    # Backups sitting in the device folder (newest first), so the admin can
    # restore straight from the folder without choosing a file from disk.
    bdir = current_app.config.get("PORTAL_BACKUP_DIR")
    folder_backups = []
    if bdir:
        try:
            from pathlib import Path
            folder_backups = [p.name for p in sorted(
                Path(bdir).glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)]
        except Exception:
            folder_backups = []
    # Online: offer restore straight from Google Drive too.
    drive_backups = []
    try:
        uri = str(current_app.config.get("SQLALCHEMY_DATABASE_URI", ""))
        if uri.startswith("postgresql"):
            from .cloud import cloud_list_backups, cloud_configured
            if cloud_configured():
                drive_backups = cloud_list_backups()
    except Exception:
        drive_backups = []
    return render_template("portal/admin/backup_restore.html", counts=counts,
                           backup_dir=bdir, folder_backups=folder_backups,
                           drive_backups=drive_backups)


@bp.route("/backup")
@login_required
@role_required("admin")
def backup():
    """Download a JSON backup of every table — works for SQLite and Postgres."""
    payload = {
        "_meta": {
            "format":     "easyplenty-pos-backup",
            "version":    1,
            "created_at": datetime.utcnow().isoformat(),
            "by":         current_user.username,
        }
    }
    for m in BACKUP_TABLES:
        payload[m.__tablename__] = [_row_to_dict(r) for r in m.query.all()]

    body = json.dumps(payload, indent=2, default=str)
    fname = f"easyplenty_backup_{date.today().isoformat()}_{datetime.now().strftime('%H%M')}.json"
    # Always keep a copy in the device Backups folder (the folder the clinic
    # syncs to Drive). Silent and best-effort, never blocks the download.
    try:
        bdir = current_app.config.get("PORTAL_BACKUP_DIR")
        if bdir:
            from pathlib import Path
            Path(bdir).mkdir(parents=True, exist_ok=True)
            (Path(bdir) / fname).write_text(body, encoding="utf-8")
    except Exception:
        pass
    # Online: also keep the backup in Google Drive, so Neon holds only records.
    try:
        uri = str(current_app.config.get("SQLALCHEMY_DATABASE_URI", ""))
        if uri.startswith("postgresql"):
            from .cloud import cloud_save_file, cloud_configured
            if cloud_configured():
                cloud_save_file(fname, "application/json", body.encode("utf-8"),
                                folder="AJOSE Backups")
    except Exception:
        pass
    audit("BACKUP_DOWNLOAD", f"size={len(body)}")
    resp = make_response(body)
    resp.headers["Content-Type"] = "application/json; charset=utf-8"
    resp.headers["Content-Disposition"] = f'attachment; filename="{fname}"'
    return resp


@bp.route("/restore", methods=["POST"])
@login_required
@role_required("admin")
def restore():
    """Restore from JSON backup. Wipes existing data first.

    Uses bulk_insert_mappings + temporarily disables FK checks so we can
    restore in any order. After insert, resets autoincrement sequences
    on Postgres so future inserts don't collide with restored IDs.
    """
    from sqlalchemy import text
    from pathlib import Path
    f = request.files.get("backup_file")
    folder_file = (request.form.get("folder_file") or "").strip()
    drive_id = (request.form.get("drive_id") or "").strip()
    confirm = request.form.get("confirm") == "yes"
    if not f and not folder_file and not drive_id:
        flash("Please choose a backup file, or pick one from the folder or Drive.", "warning")
        return redirect(url_for("portal_admin.backup_restore"))
    if not confirm:
        flash("Tick the confirmation box — restore wipes existing data.", "warning")
        return redirect(url_for("portal_admin.backup_restore"))

    # Read & parse — from the uploaded file, Google Drive, or the device folder.
    try:
        if f:
            raw = f.read().decode("utf-8")
        elif drive_id:
            from .cloud import cloud_get_file, cloud_list_backups
            rid = drive_id
            if rid == "__latest__":
                files = cloud_list_backups()
                if not files:
                    flash("No backups found in Google Drive yet.", "warning")
                    return redirect(url_for("portal_admin.backup_restore"))
                rid = files[0].get("id")
            got = cloud_get_file(rid)
            if not got:
                flash("Could not fetch that backup from Google Drive.", "danger")
                return redirect(url_for("portal_admin.backup_restore"))
            raw = got[0].decode("utf-8")
        else:
            bdir = current_app.config.get("PORTAL_BACKUP_DIR")
            if not bdir or not Path(bdir).exists():
                flash("No Backups folder is set on this device.", "danger")
                return redirect(url_for("portal_admin.backup_restore"))
            files = sorted(Path(bdir).glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            if not files:
                flash("No backup files found in the folder yet.", "warning")
                return redirect(url_for("portal_admin.backup_restore"))
            if folder_file == "__latest__":
                target = files[0]
            else:
                # Only allow a plain file name inside the folder (no paths).
                name = Path(folder_file).name
                target = Path(bdir) / name
                if not target.exists():
                    flash("That backup file is no longer in the folder.", "danger")
                    return redirect(url_for("portal_admin.backup_restore"))
            raw = target.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        flash(f"Invalid backup file: {e}", "danger")
        return redirect(url_for("portal_admin.backup_restore"))

    meta = data.get("_meta") or {}
    if meta.get("format") != "easyplenty-pos-backup":
        flash("This file is not an EASYPLENTY POS backup. "
              "Look for a file like 'easyplenty_backup_YYYY-MM-DD_HHMM.json'.",
              "danger")
        return redirect(url_for("portal_admin.backup_restore"))

    is_sqlite = db.engine.url.get_backend_name() == "sqlite"
    is_pg     = db.engine.url.get_backend_name() in ("postgresql", "postgres")

    # Keep this clinic's own logo through a restore: remember every logo setting
    # now and put them all back after, so a backup never changes, removes or
    # un-customises the logo on this device. The logo image files on disk are
    # not part of a backup, so they are never touched by a restore.
    _keep_logo = get_setting("logo_filename", "")
    _keep_logo_custom = get_setting("logo_custom", "")
    _keep_logo_ver = get_setting("logo_src_version", "")
    # Keep THIS device's own identity and activation through a restore, so loading
    # someone else's backup never turns this device into that other device or
    # changes whether it is activated. These belong to the machine, not the data.
    _keep_devkey = get_setting("device_key", "")
    _keep_actblob = get_setting("activation_blob", "")

    try:
        with db.engine.begin() as conn:
            # ── 1. DISABLE FK CHECKS so any insert order is OK ──
            if is_sqlite:
                conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
            elif is_pg:
                conn.exec_driver_sql("SET CONSTRAINTS ALL DEFERRED")

            # Some older backups name the staff table "users" instead of
            # "staff_users"; accept either so restoring never wipes the logins.
            RESTORE_ALIASES = {"staff_users": "users"}

            def _rows_for(m):
                rows = data.get(m.__tablename__)
                if rows is None and m.__tablename__ in RESTORE_ALIASES:
                    rows = data.get(RESTORE_ALIASES[m.__tablename__])
                return rows or []

            # ── 2. WIPE only the tables the backup actually provides ──
            # Chat history (messages) is NEVER wiped (it is merged below). Any
            # other table the backup does not include is also left untouched, so
            # an incomplete backup can never silently delete existing data
            # (users, stock, etc.). Tables the backup DOES include are replaced.
            for m in reversed(BACKUP_TABLES):
                if m is Message:
                    continue
                if _rows_for(m):
                    conn.exec_driver_sql(f'DELETE FROM "{m.__tablename__}"')

            # ── 3. INSERT each table from the backup ──
            inserted = {}
            for m in BACKUP_TABLES:
                rows = _rows_for(m)
                if not rows:
                    inserted[m.__tablename__] = 0
                    continue
                # Get column types for this model, and the set of valid column names
                valid_cols = {c.name for c in m.__table__.columns}
                col_types = {}
                for c in m.__table__.columns:
                    try:
                        col_types[c.name] = c.type.python_type
                    except (NotImplementedError, AttributeError):
                        col_types[c.name] = None
                cleaned = []
                for row in rows:
                    clean = {}
                    for col_name, val in row.items():
                        # Skip columns that no longer exist in the schema
                        # (forward-compat — old backups might have stale cols)
                        if col_name not in valid_cols:
                            continue
                        if val is None:
                            clean[col_name] = None
                            continue
                        py = col_types.get(col_name)
                        try:
                            if py is datetime and isinstance(val, str):
                                clean[col_name] = datetime.fromisoformat(val)
                            elif py is date and isinstance(val, str):
                                clean[col_name] = date.fromisoformat(val)
                            elif py is bool:
                                clean[col_name] = bool(val)
                            elif py is int:
                                clean[col_name] = int(val) if val != "" else 0
                            elif py is float:
                                clean[col_name] = float(val) if val != "" else 0.0
                            else:
                                clean[col_name] = val
                        except (ValueError, TypeError):
                            clean[col_name] = val
                    cleaned.append(clean)

                # Chat is not wiped above, so only add backup messages that are
                # not already here (match by id), to keep existing chat and avoid
                # duplicate key errors.
                if m is Message and cleaned:
                    existing_ids = {r[0] for r in conn.exec_driver_sql('SELECT id FROM "messages"').fetchall()}
                    cleaned = [c for c in cleaned if c.get("id") not in existing_ids]

                # Columns the backup may omit but the schema needs (NOT NULL).
                # Older backups predate newer columns like must_setup; raw SQL
                # does not apply ORM defaults, so fill a safe value per type.
                def _fallback(py):
                    if py is bool:     return False
                    if py is int:      return 0
                    if py is float:    return 0.0
                    if py is datetime: return datetime.utcnow()
                    if py is date:     return date.today()
                    return ""
                required = [c.name for c in m.__table__.columns
                            if (not c.nullable) and (not c.primary_key)]

                # Bulk insert via raw SQL — works in both Postgres and SQLite
                if cleaned:
                    cols = sorted(set().union(*[set(r.keys()) for r in cleaned]) | set(required))
                    placeholders = ", ".join(f":{c}" for c in cols)
                    col_list = ", ".join(f'"{c}"' for c in cols)
                    sql = f'INSERT INTO "{m.__tablename__}" ({col_list}) VALUES ({placeholders})'
                    # Fill every key: provided value, else a safe default for
                    # required columns, else None.
                    for c in cleaned:
                        for col in cols:
                            if col in c:
                                continue
                            c[col] = _fallback(col_types.get(col)) if col in required else None
                    conn.execute(text(sql), cleaned)
                inserted[m.__tablename__] = len(cleaned)

            # ── 4. RESET sequences on Postgres so new inserts don't collide ──
            if is_pg:
                for m in BACKUP_TABLES:
                    pk = m.__mapper__.primary_key[0].name
                    if pk == "key":  # Setting table uses string PK
                        continue
                    conn.exec_driver_sql(
                        f'SELECT setval(pg_get_serial_sequence(\'"{m.__tablename__}"\', \'{pk}\'), '
                        f'COALESCE((SELECT MAX("{pk}") FROM "{m.__tablename__}"), 1), true)'
                    )

            # ── 5. RE-ENABLE FK checks ──
            if is_sqlite:
                conn.exec_driver_sql("PRAGMA foreign_keys = ON")

    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        # Roll back so we don't leave the DB half-restored
        try: db.session.rollback()
        except Exception: pass
        flash(f"Restore failed: {e}. Check the server console for the full error.",
              "danger")
        print("=" * 64)
        print("RESTORE FAILED — full traceback:")
        print(tb)
        print("=" * 64)
        return redirect(url_for("portal_admin.backup_restore"))

    # Put this device's own logo settings back, so the restore did not change
    # the logo in any way.
    try:
        set_setting("logo_filename", _keep_logo or "")
        set_setting("logo_custom", _keep_logo_custom or "")
        set_setting("logo_src_version", _keep_logo_ver or "")
    except Exception:
        pass
    # Put this device's own identity and activation back, so a restore never
    # changes which device this is or whether it is activated. If this device had
    # no identity yet (a fresh install), clear the one that came in the backup so
    # it does not take over another device's identity: it mints its own and
    # re-activates itself on next start (it now holds data).
    try:
        set_setting("device_key", _keep_devkey or "")
        set_setting("activation_blob", _keep_actblob or "")
    except Exception:
        pass

    audit("RESTORE", f"tables={list(inserted.keys())}")
    summary = ", ".join(f"{k}={v}" for k, v in inserted.items() if v)

    # ── 6. PROPAGATE: load-to-system-first, then push onward ──
    # On the PC (local SQLite) the data has just been restored into the system.
    # Now send the records up to the online clinic and the scan/report files up
    # to Google Drive, so one restore makes every device normal again. Runs in
    # the background so the page returns at once; the online copy keeps records
    # only and the files live in Drive.
    extra_msg = ""
    master = (request.form.get("master") == "1")
    if master:
        # MASTER RESET: make the cloud and every other device match this backup
        # exactly, deletions and all. The local DB already holds the backup now.
        try:
            from .cloud import cloud_configured, force_reset_to_backup
            if cloud_configured():
                j = force_reset_to_backup()
                if j.get("ok"):
                    extra_msg = (" Every device will now reset to match this backup "
                                 "the next time it syncs (within about a minute).")
                else:
                    extra_msg = (" But sending it to the online clinic failed (" +
                                 str(j.get("error", "")) + "); try the reset again.")
            else:
                extra_msg = " (Cloud is off, so only this device was reset.)"
        except Exception as _e:
            extra_msg = " But the online reset could not run: " + str(_e)
    elif is_sqlite:
        try:
            from .cloud import cloud_configured
            if cloud_configured():
                app_obj = current_app._get_current_object()
                threading.Thread(
                    target=_post_restore_propagate, args=(app_obj,), daemon=True
                ).start()
                extra_msg = (" The records are being sent up to the online clinic "
                             "and the files to Google Drive in the background.")
        except Exception as _e:
            print("post-restore propagate note:", _e)

    head = "System reset to this backup." if master else "Restore complete."
    flash(f"{head} Records loaded: {summary}.{extra_msg} "
          "Please log out and back in to refresh your session.",
          "success")
    return redirect(url_for("portal_admin.backup_restore"))


def _post_restore_propagate(app):
    """After a PC restore: upload any local scan/report files that are not yet
    in Google Drive, then run one cloud sync so the records go up to the online
    clinic and back down merged. Best-effort and silent (background thread)."""
    import os as _os
    with app.app_context():
        try:
            from .cloud import cloud_configured, cloud_save_file, sync_once
            if not cloud_configured():
                return
            tests_dir = app.config.get("PORTAL_TESTS_DIR") or ""
            uploaded = 0
            for rec in TestRecord.query.all():
                try:
                    if getattr(rec, "drive_file_id", None):
                        continue  # already in Drive
                    raw = None
                    name = getattr(rec, "pdf_filename", None) or f"scan_{rec.id}.pdf"
                    mime = getattr(rec, "pdf_mime", None) or "application/pdf"
                    blob = getattr(rec, "pdf_blob", None)
                    if blob:
                        raw = blob
                    elif getattr(rec, "pdf_filename", None):
                        p = _os.path.join(tests_dir, rec.pdf_filename)
                        if _os.path.exists(p):
                            with open(p, "rb") as fh:
                                raw = fh.read()
                    if not raw:
                        continue
                    fid = cloud_save_file(name, mime, raw)
                    if fid:
                        rec.drive_file_id = fid
                        uploaded += 1
                except Exception:
                    continue
            if uploaded:
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
            # Push records up (and pull the merged set back down).
            try:
                sync_once()
            except Exception:
                pass
            try:
                audit("RESTORE_PROPAGATE", f"files_to_drive={uploaded}")
            except Exception:
                pass
        except Exception as e:
            print("post-restore propagate failed:", e)


# ═══════════════════════════════ MIGRATE FROM AJOSE ════════════════
# Imports an OLD AJOSE Tkinter .db backup into this Flask system.
# It MERGES — does not wipe existing data. Existing usernames/products
# are skipped to avoid collisions.

# Default password handed to every imported user. Admin can change later
# from the Users page. This password is intentionally simple so admin can
# easily distribute it to the staff.
DEFAULT_IMPORTED_USER_PASSWORD = "ajose123"

def _ajose_hash_to_password(hashed):
    """The old AJOSE app used SHA-256 hashes for passwords. We can't
    recover the original password, so we set a known default password
    so every imported user can log in immediately."""
    from werkzeug.security import generate_password_hash
    return generate_password_hash(DEFAULT_IMPORTED_USER_PASSWORD)


@bp.route("/preview-ajose", methods=["POST"])
@login_required
@role_required("admin")
def preview_ajose():
    """Open an AJOSE .db, count its rows, show date range — but import nothing."""
    import sqlite3
    import tempfile
    import os
    import traceback

    f = request.files.get("ajose_file")
    if not f or not f.filename:
        flash("Pick an AJOSE .db file to preview.", "warning")
        return redirect(url_for("portal_admin.backup_restore"))

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
    try:
        f.save(tmp.name)
        tmp.close()
        size = os.path.getsize(tmp.name)
        print(f"[PREVIEW_AJOSE] '{f.filename}' — {size:,} bytes")

        if size < 100:
            flash(f"File is empty ({size} bytes).", "danger")
            return redirect(url_for("portal_admin.backup_restore"))

        with open(tmp.name, "rb") as fh:
            magic = fh.read(16)
        if not magic.startswith(b"SQLite format 3"):
            flash("Not a SQLite database file.", "danger")
            return redirect(url_for("portal_admin.backup_restore"))

        src = sqlite3.connect(tmp.name)
        src.row_factory = sqlite3.Row

        tables = {r["name"] for r in
            src.execute("SELECT name FROM sqlite_master WHERE type='table'")}

        # Build a preview report
        report = {"filename": f.filename, "size_kb": round(size / 1024, 1),
                  "tables_found": sorted(tables), "rows": {}}

        # Headline tables we care about
        for tname in ["users", "menu_items", "treatments", "patient_records",
                      "sales", "sale_items", "prescriptions",
                      "treatment_records", "stock_ledger", "settings"]:
            if tname in tables:
                n = src.execute(f'SELECT COUNT(*) FROM "{tname}"').fetchone()[0]
                row_info = {"count": n}
                # Add date range for time-based tables
                if n > 0 and tname in ("sales", "prescriptions",
                                       "treatment_records", "stock_ledger",
                                       "patient_records"):
                    try:
                        date_col = "date"
                        result = src.execute(
                            f'SELECT MIN("{date_col}"), MAX("{date_col}") '
                            f'FROM "{tname}" WHERE "{date_col}" IS NOT NULL '
                            f'AND "{date_col}" != ""'
                        ).fetchone()
                        if result and result[0]:
                            row_info["date_from"] = str(result[0])[:10]
                            row_info["date_to"]   = str(result[1])[:10]
                    except sqlite3.Error:
                        pass
                # Total revenue for sales
                if n > 0 and tname == "sales":
                    try:
                        total = src.execute(
                            'SELECT COALESCE(SUM(total), 0) FROM "sales"'
                        ).fetchone()[0]
                        row_info["total_revenue"] = float(total or 0)
                    except sqlite3.Error:
                        pass
                report["rows"][tname] = row_info
            else:
                report["rows"][tname] = {"count": "—  (table not in file)"}

        src.close()
        print(f"[PREVIEW_AJOSE] report: {report}")

        # Save the file PERMANENTLY (until import or 24h) so the user doesn't
        # have to re-upload it.
        from pathlib import Path as _P
        BASE_DIR = _P(current_app.instance_path)
        persist_dir = BASE_DIR / "auto_backups"
        persist_dir.mkdir(parents=True, exist_ok=True)
        # Clean up any old previews so we don't accumulate forever
        for old in persist_dir.glob("AJOSE_PREVIEW_*.db"):
            try: old.unlink()
            except OSError: pass
        persist_path = persist_dir / f"AJOSE_PREVIEW_{date.today().isoformat()}.db"
        import shutil
        shutil.copy2(tmp.name, persist_path)
        print(f"[PREVIEW_AJOSE] file kept at {persist_path}")

        # Stash path in session so the import step can find it
        from flask import session
        session["ajose_preview_path"] = str(persist_path)
        session["ajose_preview_filename"] = f.filename
        report["persist_path"] = str(persist_path)

        return render_template("portal/admin/ajose_preview.html", r=report)

    except Exception as e:
        traceback.print_exc()
        flash(f"Preview failed: {e}", "danger")
        return redirect(url_for("portal_admin.backup_restore"))
    finally:
        try: os.unlink(tmp.name)
        except OSError: pass


@bp.route("/migrate-ajose", methods=["POST"])
@login_required
@role_required("admin")
def migrate_ajose():
    """Import data from an old AJOSE Tkinter SQLite (.db) backup file."""
    import sqlite3
    import tempfile
    import os
    import traceback
    from pathlib import Path

    try:
        return _migrate_ajose_inner()
    except Exception as e:
        tb = traceback.format_exc()
        print("=" * 64)
        print("[MIGRATE_AJOSE] FAILED — full traceback below")
        print(tb)
        print("=" * 64)
        flash(f"AJOSE import failed: {e}. "
              f"Check the black start.bat window for the full error.",
              "danger")
        return redirect(url_for("portal_admin.backup_restore"))


def _migrate_ajose_inner():
    """The actual import logic — wrapped above so we always see errors.

    Can be called two ways:
      1. With a file upload (ajose_file in request.files) — old behaviour
      2. With a confirm-from-preview (use_previewed=yes in form) — uses
         the file already saved during preview, so user doesn't re-upload

    A form field 'import_section' chooses what gets imported:
      - 'all'      = everything (default)
      - 'products' = only menu_items + inventory + treatments
      - 'sales'    = only sales / sale_items / treatment_records / prescriptions
      - 'users'    = only the staff accounts
    """
    import sqlite3
    import tempfile
    import os
    import shutil
    from pathlib import Path
    from flask import session

    import_section = (request.form.get("import_section") or "all").lower()
    if import_section not in ("all", "products", "sales", "users"):
        import_section = "all"
    # Helpers used in the import-section gates below
    do_users    = import_section in ("all", "users")
    do_products = import_section in ("all", "products")
    do_sales    = import_section in ("all", "sales")
    # Patients + prescriptions go with the sales section since they are
    # tied to clinical history. Settings always import.
    do_patients = import_section in ("all", "sales")
    print(f"[MIGRATE_AJOSE] section requested: {import_section!r}")

    use_previewed = request.form.get("use_previewed") == "yes"
    tmp_path = None
    cleanup_after = True
    src_filename = "unknown"

    if use_previewed:
        # Use the file persisted during preview — no re-upload
        persist_path = session.get("ajose_preview_path")
        src_filename = session.get("ajose_preview_filename", "previewed file")
        if not persist_path or not Path(persist_path).exists():
            flash("Session expired — please run Preview again.", "warning")
            return redirect(url_for("portal_admin.backup_restore"))
        tmp_path = persist_path
        cleanup_after = False  # We'll delete it after success
        print(f"[MIGRATE_AJOSE] using previewed file '{src_filename}' from {tmp_path}")
    else:
        f = request.files.get("ajose_file")
        if not f or not f.filename:
            flash("Pick an AJOSE .db file to import.", "warning")
            return redirect(url_for("portal_admin.backup_restore"))
        src_filename = f.filename
        print(f"[MIGRATE_AJOSE] received file '{f.filename}'")
        # Save uploaded file to a temp path so sqlite3 can open it
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        tmp_path = tmp.name
        try:
            f.save(tmp.name)
            tmp.close()
        except Exception as e:
            flash(f"Could not save uploaded file: {e}", "danger")
            return redirect(url_for("portal_admin.backup_restore"))

    try:
        size = os.path.getsize(tmp_path)
        print(f"[MIGRATE_AJOSE] working file {tmp_path} — size {size} bytes")

        if size < 100:
            flash(f"File is empty or too small ({size} bytes). "
                  f"Did you upload the right file?", "danger")
            return redirect(url_for("portal_admin.backup_restore"))

        # Verify it's a SQLite file by checking the magic header
        with open(tmp_path, "rb") as fh:
            magic = fh.read(16)
        if not magic.startswith(b"SQLite format 3"):
            flash(f"This file is not a SQLite database. "
                  f"AJOSE backups start with 'SQLite format 3'. "
                  f"Your file starts with: {magic[:20]!r}. "
                  f"Make sure you uploaded the .db file directly, "
                  f"not a zip or pdf.",
                  "danger")
            print(f"[MIGRATE_AJOSE] not SQLite — magic={magic[:20]!r}")
            return redirect(url_for("portal_admin.backup_restore"))

        try:
            src = sqlite3.connect(tmp_path)
            src.row_factory = sqlite3.Row
            # Quick read-test
            tables = [r["name"] for r in
                src.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            print(f"[MIGRATE_AJOSE] tables found: {tables}")
        except sqlite3.DatabaseError as e:
            flash(f"Could not open as SQLite: {e}", "danger")
            print(f"[MIGRATE_AJOSE] sqlite3 error: {e}")
            return redirect(url_for("portal_admin.backup_restore"))

        # Sanity check: is it actually an AJOSE backup?
        ajose_signature = {"users", "menu_items", "treatments"}
        if not ajose_signature.intersection(tables):
            flash(f"This SQLite file doesn't look like an AJOSE backup. "
                  f"It has tables: {', '.join(tables[:10])}. "
                  f"AJOSE backups should have at least 'users', 'menu_items', "
                  f"or 'treatments'.",
                  "warning")
            return redirect(url_for("portal_admin.backup_restore"))

        existing_tables = set(tables)

        counts = {"users": 0, "users_skipped": 0,
                  "stock": 0, "stock_skipped": 0,
                  "services": 0, "services_skipped": 0,
                  "patients": 0, "patients_skipped": 0,
                  "sales": 0,
                  "settings": 0}
        warnings = []

        # All inserts below run inside no_autoflush — SQLAlchemy won't try to
        # flush pending objects mid-loop, which avoids the autoflush errors.
        with db.session.no_autoflush:
                # ── USERS ──
            if do_users and "users" in existing_tables:
                for row in src.execute("SELECT * FROM users"):
                    username = (row["username"] or "").strip().lower()
                    if not username:
                        continue
                    existing = StaffUser.query.filter(
                        db.func.lower(StaffUser.username) == username
                    ).first()
                    if existing:
                        counts["users_skipped"] += 1
                        continue
                    role = (row["role"] or "").strip().lower()
                    if role not in ("admin", "nurse", "doctor", "cashier"):
                        role = "cashier"
                    u = StaffUser(
                        username=username,
                        full_name=(row["username"] or username).title(),
                        role=role,
                        active=bool(row["active"]) if row["active"] is not None else True,
                        password=_ajose_hash_to_password(row["password"]),
                    )
                    try:
                        if "security_question" in row.keys() and row["security_question"]:
                            u.sec_q1 = row["security_question"]
                    except Exception:
                        pass
                    try:
                        db.session.add(u)
                        db.session.flush()
                        counts["users"] += 1
                    except Exception as e:
                        db.session.rollback()
                        counts["users_skipped"] += 1
                        print(f"[MIGRATE_AJOSE] skipped user '{username}': {e}")
                warnings.append(
                    f"Imported {counts['users']} users. Their login password "
                    f"is: ajose123 — give it to them. They can change it from "
                    f"their account.")

            # ── MENU ITEMS / INVENTORY → Stock ──
            # Capture EVERY column from AJOSE menu_items. Known fields go to
            # matching Stock columns; any unknown columns are dumped into the
            # 'notes' field so nothing is lost.
            # Known fields we map directly:
            KNOWN_STOCK_FIELDS = {
                "id", "name", "price", "cost_price", "category",
                "quantity", "active", "pieces_per_bottle",
                "piece_price", "bottle_qty", "piece_qty",
            }
            from datetime import date as _date_only
            counts["stock_renamed"] = 0  # duplicates kept as "(imported)"

            if do_products and "menu_items" in existing_tables:
                for row in src.execute("SELECT * FROM menu_items"):
                    raw_name = (row["name"] or "").strip()
                    if not raw_name:
                        continue

                    # Case- and whitespace-insensitive duplicate check
                    existing = Stock.query.filter(
                        db.func.lower(db.func.trim(Stock.name)) == raw_name.lower()
                    ).first()
                    if existing:
                        # Rename to "Original Name (imported)" so user keeps BOTH
                        candidate = f"{raw_name} (imported)"
                        i = 2
                        while Stock.query.filter(
                            db.func.lower(Stock.name) == candidate.lower()
                        ).first():
                            candidate = f"{raw_name} (imported {i})"
                            i += 1
                        name = candidate
                        counts["stock_renamed"] += 1
                    else:
                        name = raw_name

                    # Pull standard fields safely
                    keys = set(row.keys())
                    def _g(col, default=None):
                        return row[col] if col in keys and row[col] is not None else default

                    bottle_qty  = _g("bottle_qty", _g("quantity", 0))
                    piece_qty   = _g("piece_qty",  0)
                    pcs_per_btl = _g("pieces_per_bottle", 1)
                    piece_price = _g("piece_price", 0)

                    # Collect every unknown column into the notes field
                    extra_lines = ["[AJOSE Historical Data]",
                                   f"Imported from AJOSE on {_date_only.today().isoformat()}"]
                    for col in keys:
                        if col in KNOWN_STOCK_FIELDS:
                            continue
                        val = row[col]
                        if val is None or str(val).strip() == "":
                            continue
                        extra_lines.append(f"{col}: {val}")
                    notes_text = "\n".join(extra_lines) if len(extra_lines) > 2 else "\n".join(extra_lines[:2])

                    try:
                        db.session.add(Stock(
                            name=name,
                            category=_g("category"),
                            unit_price=float(_g("price", 0) or 0),
                            cost_price=float(_g("cost_price", 0) or 0),
                            bottle_qty=int(bottle_qty or 0),
                            piece_qty=int(piece_qty or 0),
                            pcs_per_bottle=int(pcs_per_btl or 1),
                            piece_price=float(piece_price or 0),
                            active=bool(_g("active", True)),
                            notes=notes_text,
                        ))
                        db.session.flush()
                        counts["stock"] += 1
                    except Exception as e:
                        db.session.rollback()
                        counts["stock_skipped"] += 1
                        print(f"[MIGRATE_AJOSE] skipped stock '{name}': {e}")

                # ── Also capture rows from 'inventory' table if it exists,
                # because some AJOSE versions used `inventory` instead of
                # (or in addition to) menu_items.
                if do_products and "inventory" in existing_tables:
                    print(f"[MIGRATE_AJOSE] Also reading 'inventory' table…")
                    for row in src.execute("SELECT * FROM inventory"):
                        keys = set(row.keys())
                        raw_name = ""
                        for ncol in ("name", "item_name", "product_name", "title"):
                            if ncol in keys and row[ncol]:
                                raw_name = str(row[ncol]).strip()
                                break
                        if not raw_name:
                            continue
                        existing = Stock.query.filter(
                            db.func.lower(db.func.trim(Stock.name)) == raw_name.lower()
                        ).first()
                        if existing:
                            counts["stock_skipped"] += 1
                            continue
                        # Dump every column in notes since structure is unknown
                        notes = ["[AJOSE Historical Data — from 'inventory' table]",
                                 f"Imported on {_date_only.today().isoformat()}"]
                        for col in keys:
                            v = row[col]
                            if v is None or str(v).strip() == "":
                                continue
                            notes.append(f"{col}: {v}")
                        try:
                            db.session.add(Stock(
                                name=raw_name,
                                unit_price=float(row["price"]) if "price" in keys and row["price"] else 0,
                                bottle_qty=int(row["quantity"]) if "quantity" in keys and row["quantity"] else 0,
                                pcs_per_bottle=1,
                                active=True,
                                notes="\n".join(notes),
                            ))
                            db.session.flush()
                            counts["stock"] += 1
                        except Exception as e:
                            db.session.rollback()
                            counts["stock_skipped"] += 1
                            print(f"[MIGRATE_AJOSE] skipped inventory '{raw_name}': {e}")

            # ── TREATMENTS → Service ──
            if do_products and "treatments" in existing_tables:
                for row in src.execute("SELECT * FROM treatments"):
                    name = (row["name"] or "").strip()
                    if not name:
                        continue
                    existing = Service.query.filter(
                        db.func.lower(db.func.trim(Service.name)) == name.lower()
                    ).first()
                    if existing:
                        counts["services_skipped"] += 1
                        continue
                    try:
                        db.session.add(Service(
                            name=name,
                            price=float(row["price"] or 0),
                            active=bool(row["active"]) if row["active"] is not None else True,
                        ))
                        db.session.flush()
                        counts["services"] += 1
                    except Exception as e:
                        db.session.rollback()
                        counts["services_skipped"] += 1
                        print(f"[MIGRATE_AJOSE] skipped service '{name}': {e}")

            # ── PATIENTS (full schema mapping with all medical history) ──
            if do_patients and "patient_records" in existing_tables:
                from .utils import gen_patient_code
                for row in src.execute("SELECT * FROM patient_records"):
                    keys = set(row.keys())
                    name = (row["full_name"] or "").strip() if "full_name" in keys else ""
                    if not name:
                        continue
                    pcode = (row["patient_id"] or "").strip() if "patient_id" in keys and row["patient_id"] else None
                    if pcode and Patient.query.filter_by(patient_code=pcode).first():
                        counts["patients_skipped"] += 1
                        continue
                    if not pcode:
                        pcode = gen_patient_code()

                    # Parse DOB string -> date if provided
                    dob = None
                    if "dob" in keys and row["dob"]:
                        try:
                            from datetime import date as _d
                            dob = _d.fromisoformat(str(row["dob"])[:10])
                        except (ValueError, TypeError):
                            dob = None

                    def _g(k):
                        return row[k] if k in keys and row[k] is not None and str(row[k]).strip() != "" else None

                    p = Patient(
                        patient_code=pcode,
                        full_name=name,
                        age=int(row["age"]) if _g("age") else None,
                        date_of_birth=dob,
                        sex=_g("sex"),
                        phone=_g("phone"),
                        address=_g("address"),
                        nok_name=_g("next_of_kin"),
                        # Map old long-form medical history fields:
                        chronic_conditions=_g("past_medical"),
                        current_medications=_g("drug_history"),
                        family_history=_g("family_history"),
                    )
                    db.session.add(p)
                    counts["patients"] += 1

            # ── SALES + SALE ITEMS (keep original dates, tag as historical) ──
            if do_sales and "sales" in existing_tables:
                from .models import Sale, SaleItem
                from datetime import datetime as _dt, date as _d
                counts["sales"] = 0
                counts["sales_skipped"] = 0
                # Build a name → Stock lookup so we can link sale items to products
                stock_lookup = {s.name.strip().lower(): s
                                for s in Stock.query.filter_by(active=True).all()}
                service_lookup = {s.name.strip().lower(): s
                                  for s in Service.query.filter_by(active=True).all()}

                for srow in src.execute("SELECT * FROM sales ORDER BY id"):
                    skeys = set(srow.keys())
                    inv = (srow["invoice_number"] or "").strip() if "invoice_number" in skeys else ""
                    # Skip if we already imported this invoice
                    if inv and Sale.query.filter_by(receipt_no=inv).first():
                        counts["sales_skipped"] += 1
                        continue
                    # Combine date + time strings into a single datetime
                    date_str = str(srow["date"] or "")[:10] if "date" in skeys else ""
                    time_str = str(srow["time"] or "00:00:00") if "time" in skeys else "00:00:00"
                    try:
                        sale_dt = _dt.fromisoformat(f"{date_str}T{time_str[:8]}")
                    except (ValueError, TypeError):
                        try:
                            sale_dt = _dt.fromisoformat(date_str)
                        except (ValueError, TypeError):
                            sale_dt = _dt.utcnow()

                    total = float(srow["total"] or 0) if "total" in skeys else 0
                    if total <= 0:
                        continue   # skip empty / void sales

                    # AJOSE may store the cashier name under any of these
                    # column names; keep the first non-empty one.
                    legacy_name = None
                    for c in ("cashier", "cashier_name", "served_by",
                              "user", "username", "staff", "operator"):
                        if c in skeys and srow[c]:
                            legacy_name = str(srow[c]).strip()
                            break

                    sale = Sale(
                        receipt_no=inv or f"AJ-{srow['id']}",
                        cashier_id=None,
                        total=total,
                        payment_method=(srow["payment_method"] or "CASH") if "payment_method" in skeys else "CASH",
                        created_at=sale_dt,
                        legacy_cashier_name=legacy_name,
                    )
                    db.session.add(sale)
                    db.session.flush()  # get sale.id

                    # Insert the sale's line items
                    if "sale_items" in existing_tables:
                        for irow in src.execute(
                                "SELECT * FROM sale_items WHERE sale_id=?", (srow["id"],)):
                            ikeys = set(irow.keys())
                            item_name = (irow["item_name"] or "Unknown") if "item_name" in ikeys else "Unknown"
                            qty       = int(irow["quantity"] or 1) if "quantity" in ikeys else 1
                            unit      = float(irow["unit_price"] or 0) if "unit_price" in ikeys else 0
                            cost      = float(irow["cost_price"] or 0) if "cost_price" in ikeys else 0
                            sub       = float(irow["total"] or qty * unit) if "total" in ikeys else qty * unit

                            # Try to link it to a known stock/service
                            item_type = "STOCK"
                            item_id   = 0
                            kind      = "BOTTLE"
                            lookup_key = item_name.strip().lower()
                            # Strip common suffixes that AJOSE used
                            for sfx in [" (bottle)", " (piece)", " (pcs)", " (btl)"]:
                                if lookup_key.endswith(sfx):
                                    lookup_key = lookup_key[:-len(sfx)]
                                    kind = "PIECE" if "piece" in sfx or "pc" in sfx else "BOTTLE"
                                    break
                            if lookup_key in stock_lookup:
                                item_id = stock_lookup[lookup_key].id
                            elif lookup_key in service_lookup:
                                item_type = "SERVICE"
                                item_id   = service_lookup[lookup_key].id
                                kind      = None

                            db.session.add(SaleItem(
                                sale_id=sale.id,
                                item_type=item_type, item_id=item_id,
                                kind=kind if item_type == "STOCK" else None,
                                name=item_name + "  [AJOSE Historical]",
                                qty=qty, unit_price=unit,
                                cost_price=cost, subtotal=sub,
                            ))
                    counts["sales"] += 1

            # ── PRESCRIPTIONS (historical, attach to a phantom visit per patient) ──
            if do_sales and "prescriptions" in existing_tables:
                from .models import Visit, Prescription
                from datetime import datetime as _dt
                counts["prescriptions"] = 0
                for prow in src.execute("SELECT * FROM prescriptions ORDER BY id"):
                    pkeys = set(prow.keys())
                    pname = (prow["patient_name"] or "").strip() if "patient_name" in pkeys else ""
                    if not pname:
                        continue
                    # Find the patient (case-insensitive match on full_name)
                    patient = Patient.query.filter(
                        db.func.lower(Patient.full_name) == pname.lower()
                    ).first()
                    if not patient:
                        # Auto-create a stub patient so the Rx isn't orphaned
                        from .utils import gen_patient_code
                        patient = Patient(
                            patient_code=gen_patient_code(),
                            full_name=pname,
                            age=int(prow["patient_age"]) if "patient_age" in pkeys and prow["patient_age"] else None,
                            sex=(prow["patient_gender"] or None) if "patient_gender" in pkeys else None,
                            phone=(prow["patient_phone"] or None) if "patient_phone" in pkeys else None,
                        )
                        db.session.add(patient)
                        db.session.flush()

                    # Parse date
                    date_str = str(prow["date"] or "")[:10] if "date" in pkeys else ""
                    time_str = str(prow["time"] or "00:00:00") if "time" in pkeys else "00:00:00"
                    try:
                        rx_dt = _dt.fromisoformat(f"{date_str}T{time_str[:8]}")
                    except (ValueError, TypeError):
                        rx_dt = _dt.utcnow()

                    # Create a completed visit + prescription pair
                    v = Visit(
                        patient_id=patient.id,
                        status="COMPLETED",
                        complaint=(prow["diagnosis"] or "")[:500] if "diagnosis" in pkeys else None,
                        visit_date=rx_dt,
                    )
                    db.session.add(v)
                    db.session.flush()
                    rx_text = "[AJOSE Historical]\n"
                    if "drugs" in pkeys and prow["drugs"]:
                        rx_text += f"Drugs: {prow['drugs']}\n"
                    if "instructions" in pkeys and prow["instructions"]:
                        rx_text += f"Instructions: {prow['instructions']}\n"
                    if "treatment_name" in pkeys and prow["treatment_name"]:
                        rx_text += f"Treatment: {prow['treatment_name']}\n"
                    db.session.add(Prescription(
                        visit_id=v.id,
                        diagnosis=(prow["diagnosis"] or None) if "diagnosis" in pkeys else None,
                        prescription=rx_text.strip(),
                        created_at=rx_dt,
                    ))
                    counts["prescriptions"] += 1

            # ── TREATMENT RECORDS (extra historical receipts) ──
            if do_sales and "treatment_records" in existing_tables:
                from .models import Sale, SaleItem
                from datetime import datetime as _dt
                counts["treatment_records"] = 0
                for trow in src.execute("SELECT * FROM treatment_records ORDER BY id"):
                    tkeys = set(trow.keys())
                    rcpt = (trow["receipt_number"] or "").strip() if "receipt_number" in tkeys else ""
                    if rcpt and Sale.query.filter_by(receipt_no=rcpt).first():
                        continue  # already in sales
                    date_str = str(trow["date"] or "")[:10] if "date" in tkeys else ""
                    time_str = str(trow["time"] or "00:00:00") if "time" in tkeys else "00:00:00"
                    try:
                        tdt = _dt.fromisoformat(f"{date_str}T{time_str[:8]}")
                    except (ValueError, TypeError):
                        tdt = _dt.utcnow()
                    amount = float(trow["amount_paid"] or 0) if "amount_paid" in tkeys else \
                             float(trow["treatment_price"] or 0) if "treatment_price" in tkeys else 0
                    if amount <= 0:
                        continue
                    legacy_name = None
                    for c in ("cashier", "cashier_name", "served_by",
                              "user", "username", "staff", "operator", "doctor", "nurse"):
                        if c in tkeys and trow[c]:
                            legacy_name = str(trow[c]).strip()
                            break
                    sale = Sale(
                        receipt_no=rcpt or f"AJ-T-{trow['id']}",
                        cashier_id=None,
                        total=amount,
                        payment_method=(trow["payment_method"] or "CASH") if "payment_method" in tkeys else "CASH",
                        created_at=tdt,
                        legacy_cashier_name=legacy_name,
                    )
                    db.session.add(sale)
                    db.session.flush()
                    db.session.add(SaleItem(
                        sale_id=sale.id,
                        item_type="SERVICE", item_id=0, kind=None,
                        name=((trow["treatment_name"] or "Treatment") if "treatment_name" in tkeys else "Treatment") + "  [AJOSE Historical]",
                        qty=1, unit_price=amount, cost_price=0, subtotal=amount,
                    ))
                    counts["treatment_records"] += 1

            # ── SETTINGS ──
            if "settings" in existing_tables:
                for row in src.execute("SELECT key, value FROM settings"):
                    k, v = row["key"], row["value"]
                    if not k or v is None:
                        continue
                    # Only carry over known clinic-info settings; never overwrite
                    # newer fields we already track (currency, etc.) unless they're
                    # empty.
                    allowed = {"clinic_name", "clinic_tagline", "clinic_address",
                               "clinic_phone", "clinic_email", "currency_symbol",
                               "registration_fee", "consultation_fee",
                               "receipt_header", "receipt_footer", "receipt_motto"}
                    if k not in allowed:
                        continue
                    existing = db.session.get(Setting, k)
                    if existing and (existing.value or "").strip():
                        continue
                    set_setting(k, str(v))
                    counts["settings"] += 1

        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            flash(f"Migration commit failed: {e}", "danger")
            return redirect(url_for("portal_admin.backup_restore"))

        src.close()
        audit("MIGRATE_AJOSE", str(counts))

        msg = (f"AJOSE import done. "
               f"Users: +{counts['users']} ({counts['users_skipped']} skipped) · "
               f"Products: +{counts['stock']} ({counts['stock_skipped']} skipped, "
               f"{counts.get('stock_renamed', 0)} kept-as-imported) · "
               f"Services: +{counts['services']} ({counts['services_skipped']} skipped) · "
               f"Patients: +{counts['patients']} ({counts['patients_skipped']} skipped) · "
               f"Sales: +{counts.get('sales', 0)} · "
               f"Prescriptions: +{counts.get('prescriptions', 0)} · "
               f"Treatments: +{counts.get('treatment_records', 0)} · "
               f"Settings: +{counts['settings']}.")
        for w in warnings:
            msg += " " + w
        flash(msg, "success")
        return redirect(url_for("portal_admin.backup_restore"))

    finally:
        if cleanup_after and tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        # Clear the session preview so it's not reused stale
        from flask import session
        session.pop("ajose_preview_path", None)
        session.pop("ajose_preview_filename", None)
        # And remove the persisted file
        if not cleanup_after and tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


# ═══════════════════════════════ FACTORY RESET ══════════════════════
# Two destructive reset operations, both gated behind:
#   - admin role
#   - typed confirmation phrase ("RESET EVERYTHING" / "RESET SALES")
#   - explicit checkbox tick
#   - auto-backup downloaded before wipe (forced)

def _auto_backup_to_disk():
    """Create a timestamped backup file in BASE_DIR/auto_backups/ before any
    destructive operation. Returns the file path on disk. Never raises —
    if backup fails, returns None and the caller decides whether to proceed."""
    from pathlib import Path as _P
    BASE_DIR = _P(current_app.instance_path)
    try:
        backup_dir = BASE_DIR / "auto_backups"
        backup_dir.mkdir(parents=True, exist_ok=True)

        payload = {
            "_meta": {
                "format":     "easyplenty-pos-backup",
                "version":    1,
                "created_at": datetime.utcnow().isoformat(),
                "by":         current_user.username,
                "reason":     "pre-reset auto-backup",
            }
        }
        for m in BACKUP_TABLES:
            payload[m.__tablename__] = [_row_to_dict(r) for r in m.query.all()]
        body = json.dumps(payload, indent=2, default=str)

        fname = (f"PRE_RESET_BACKUP_{date.today().isoformat()}_"
                 f"{datetime.now().strftime('%H%M%S')}.json")
        fpath = backup_dir / fname
        fpath.write_text(body, encoding="utf-8")
        print(f"[RESET] Auto-backup saved: {fpath} ({len(body):,} bytes)")
        return str(fpath)
    except Exception as e:
        print(f"[RESET] Auto-backup FAILED: {e}")
        return None


# Tables to wipe per scope. Order matters — children before parents
# so FK constraints don't bite even if they were enforced.
SALES_ONLY_TABLES = [SaleItem, Sale]
EVERYTHING_TABLES_KEEP_ADMIN = [
    SaleItem, Sale,
    Prescription, Vital, Visit,
    Message,
    Patient,
    Stock, Service,
    AuditLog,
    # StaffUser handled separately — we keep ONE admin
]


def _wipe_tables(table_list):
    """Delete all rows from the given models in order. Uses raw SQL inside
    one transaction with FK checks disabled for SQLite (and deferred for PG)."""
    from sqlalchemy import text
    is_sqlite = db.engine.url.get_backend_name() == "sqlite"
    is_pg     = db.engine.url.get_backend_name() in ("postgresql", "postgres")
    with db.engine.begin() as conn:
        if is_sqlite:
            conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
        elif is_pg:
            conn.exec_driver_sql("SET CONSTRAINTS ALL DEFERRED")
        for m in table_list:
            conn.exec_driver_sql(f'DELETE FROM "{m.__tablename__}"')
        if is_sqlite:
            conn.exec_driver_sql("PRAGMA foreign_keys = ON")


@bp.route("/reset-sales", methods=["POST"])
@login_required
@role_required("admin")
def reset_sales():
    """Wipe ALL sales + sale items only. Keep users, products, services,
    patients, prescriptions, visits, vitals, settings, messages, audit log."""
    typed = (request.form.get("confirm_phrase") or "").strip()
    checkbox = request.form.get("confirm_checkbox") == "yes"

    if not checkbox:
        flash("You must tick the confirmation checkbox.", "warning")
        return redirect(url_for("portal_admin.backup_restore"))
    if typed.upper() != "RESET SALES":
        flash("You must type 'RESET SALES' exactly (uppercase, no quotes) "
              "to confirm. Nothing was changed.", "danger")
        return redirect(url_for("portal_admin.backup_restore"))

    # Forced auto-backup first
    backup_path = _auto_backup_to_disk()
    if backup_path is None:
        flash("Auto-backup could not be created. Reset aborted as a safety "
              "measure. Check disk space and try again.", "danger")
        return redirect(url_for("portal_admin.backup_restore"))

    # Count before deleting (for the success message)
    before = {
        "sales":       Sale.query.count(),
        "sale_items":  SaleItem.query.count(),
    }

    try:
        _wipe_tables(SALES_ONLY_TABLES)
    except Exception as e:
        import traceback
        traceback.print_exc()
        flash(f"Reset failed: {e}. Your auto-backup is at: {backup_path}",
              "danger")
        return redirect(url_for("portal_admin.backup_restore"))

    audit("RESET_SALES", f"deleted_sales={before['sales']} "
                         f"deleted_items={before['sale_items']} "
                         f"backup={backup_path}")
    from pathlib import Path
    flash(f"✓ Reset sales complete. Deleted {before['sales']} sales "
          f"and {before['sale_items']} line items. Earnings are now ₦0.00. "
          f"Auto-backup saved at: auto_backups/{Path(backup_path).name}",
          "success")
    return redirect(url_for("portal_admin.backup_restore"))


@bp.route("/reset-everything", methods=["POST"])
@login_required
@role_required("admin")
def reset_everything():
    """Full factory reset. Wipes all data EXCEPT clinic settings (name,
    address, logo, currency). Replaces all users with a single fresh
    'admin' account whose password is '0000'."""
    from werkzeug.security import generate_password_hash

    typed = (request.form.get("confirm_phrase") or "").strip()
    checkbox = request.form.get("confirm_checkbox") == "yes"

    if not checkbox:
        flash("You must tick the confirmation checkbox.", "warning")
        return redirect(url_for("portal_admin.backup_restore"))
    if typed.upper() != "RESET EVERYTHING":
        flash("You must type 'RESET EVERYTHING' exactly (uppercase, no quotes) "
              "to confirm. Nothing was changed.", "danger")
        return redirect(url_for("portal_admin.backup_restore"))

    # Forced auto-backup first
    backup_path = _auto_backup_to_disk()
    if backup_path is None:
        flash("Auto-backup could not be created. Reset aborted as a safety "
              "measure. Check disk space and try again.", "danger")
        return redirect(url_for("portal_admin.backup_restore"))

    # Count before deleting
    before = {
        "sales":      Sale.query.count(),
        "patients":   Patient.query.count(),
        "visits":     Visit.query.count(),
        "stock":      Stock.query.count(),
        "services":   Service.query.count(),
        "users":      StaffUser.query.count(),
        "messages":   Message.query.count(),
    }

    try:
        # Wipe all data tables (preserves Setting)
        _wipe_tables(EVERYTHING_TABLES_KEEP_ADMIN)
        # Wipe all users separately, then recreate a fresh admin
        from sqlalchemy import text
        with db.engine.begin() as conn:
            conn.exec_driver_sql('DELETE FROM "staff_users"')
        # Create the fresh admin user
        fresh = StaffUser(
            username="admin",
            full_name="Administrator",
            role="admin",
            active=True,
            password=generate_password_hash("0000"),
            must_setup=True,
        )
        db.session.add(fresh)
        db.session.commit()
    except Exception as e:
        import traceback
        traceback.print_exc()
        flash(f"Reset failed: {e}. Your auto-backup is at: {backup_path}",
              "danger")
        return redirect(url_for("portal_admin.backup_restore"))

    audit("RESET_EVERYTHING",
          f"deleted: sales={before['sales']} patients={before['patients']} "
          f"stock={before['stock']} services={before['services']} "
          f"users={before['users']} messages={before['messages']} "
          f"backup={backup_path}")

    # Force everyone to log in again with the new fresh admin
    from flask_login import logout_user
    from pathlib import Path
    logout_user()
    flash(f"✓ Factory reset complete. Auto-backup saved at: "
          f"auto_backups/{Path(backup_path).name}. "
          f"Please log in again as admin / 0000 "
          f"and then set up your users.",
          "success")
    return redirect(url_for("portal_auth.login"))


# ═══════════════════════════════ EXPORT / IMPORT ════════════════════
import csv
import io


def _xlsx_or_csv(rows, headers, filename_base, fmt):
    """Build either a CSV or XLSX response from rows + headers."""
    from flask import make_response, send_file
    if fmt == "xlsx":
        try:
            from openpyxl import Workbook
        except ImportError:
            flash("openpyxl not installed — falling back to CSV.", "warning")
            fmt = "csv"
    if fmt == "xlsx":
        wb = Workbook()
        ws = wb.active
        ws.title = "Sheet1"
        ws.append(headers)
        for r in rows:
            ws.append(list(r))
        # Bold header row
        from openpyxl.styles import Font
        for cell in ws[1]:
            cell.font = Font(bold=True)
        # Auto-widen
        for col_idx, header in enumerate(headers, start=1):
            longest = max([len(str(header))] +
                          [len(str(r[col_idx-1]) if col_idx-1 < len(r) else "") for r in rows] or [10])
            ws.column_dimensions[ws.cell(row=1, column=col_idx).column_letter].width = min(longest + 2, 50)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return send_file(buf, as_attachment=True,
                         download_name=f"{filename_base}.xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    # CSV path
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(headers)
    for r in rows:
        writer.writerow(r)
    resp = make_response(out.getvalue())
    resp.headers["Content-Type"] = "text/csv; charset=utf-8"
    resp.headers["Content-Disposition"] = f"attachment; filename={filename_base}.csv"
    return resp


# ─── PATIENTS EXPORT (admin + nurse) ────────────────────────────────
PATIENT_EXPORT_HEADERS = [
    "Code", "Full Name", "Date of Birth", "Age", "Sex", "Marital Status",
    "Occupation", "Religion", "Tribe", "State of Origin",
    "Phone", "Address",
    "Next of Kin Name", "Next of Kin Phone", "Next of Kin Relationship",
    "Blood Group", "Genotype", "Allergies",
    "Chronic Conditions", "Current Medications",
    "Past Surgeries", "Family History", "Smokes", "Drinks Alcohol",
    "HMO Name", "HMO Number", "Payment Plan",
    "Created At",
]


@bp.route("/patients/export.<fmt>")
@login_required
@role_required("admin", "nurse")
def patients_export(fmt):
    if fmt not in ("csv", "xlsx"):
        abort(400)
    q = (request.args.get("q") or "").strip()
    query = Patient.query
    if q:
        like = f"%{q}%"
        query = query.filter(db.or_(
            Patient.full_name.ilike(like),
            Patient.phone.ilike(like),
            Patient.patient_code.ilike(like)))
    patients = query.order_by(Patient.id).all()
    rows = []
    for p in patients:
        rows.append([
            p.patient_code, p.full_name,
            p.date_of_birth.isoformat() if p.date_of_birth else "",
            p.computed_age if p.computed_age is not None else "",
            p.sex or "", p.marital_status or "",
            p.occupation or "", p.religion or "", p.tribe or "", p.state_of_origin or "",
            p.phone or "", p.address or "",
            p.nok_name or "", p.nok_phone or "", p.nok_relationship or "",
            p.blood_group or "", p.genotype or "", p.allergies or "",
            p.chronic_conditions or "", p.current_medications or "",
            p.past_surgeries or "", p.family_history or "",
            p.smokes or "", p.drinks_alcohol or "",
            p.hmo_name or "", p.hmo_number or "", p.payment_plan or "",
            p.created_at.strftime("%Y-%m-%d %H:%M") if p.created_at else "",
        ])
    audit("PATIENTS_EXPORT", f"fmt={fmt} rows={len(rows)}")
    return _xlsx_or_csv(rows, PATIENT_EXPORT_HEADERS,
                        f"patients_{date.today().isoformat()}", fmt)


# ─── STOCK EXPORT / TEMPLATE / IMPORT ───────────────────────────────
STOCK_IMPORT_HEADERS = [
    "Name", "Category", "Price", "Cost",
    "Bottle Qty", "Pcs/Bottle", "Piece Qty", "Piece Price", "Reorder Level",
]


@bp.route("/stock/export.<fmt>")
@login_required
@role_required("admin")
def stock_export(fmt):
    if fmt not in ("csv", "xlsx"):
        abort(400)
    items = Stock.query.filter_by(active=True).order_by(Stock.name).all()
    rows = []
    for s in items:
        rows.append([
            s.name, s.category or "",
            float(s.unit_price or 0), float(s.cost_price or 0),
            s.bottle_qty or 0, s.pcs_per_bottle or 0,
            s.piece_qty or 0, float(s.piece_price or 0),
            s.reorder_level or 0,
        ])
    audit("STOCK_EXPORT", f"fmt={fmt} rows={len(rows)}")
    return _xlsx_or_csv(rows, STOCK_IMPORT_HEADERS,
                        f"stock_{date.today().isoformat()}", fmt)


@bp.route("/stock/template.<fmt>")
@login_required
@role_required("admin")
def stock_template(fmt):
    """Download a blank template with example rows so admin knows the format."""
    if fmt not in ("csv", "xlsx"):
        abort(400)
    example_rows = [
        ["Paracetamol 500mg",  "Drugs",  3500, 3000, 5, 10, 4, 50,  3],
        ["Vitamin C 1000mg",   "Herbal", 2500, 2000, 8, 20, 0, 150, 2],
        ["Cough Syrup 100ml",  "Drugs",  1200, 1000, 3,  0, 0, 0,   1],
    ]
    return _xlsx_or_csv(example_rows, STOCK_IMPORT_HEADERS, "stock_template", fmt)


@bp.route("/stock/import", methods=["POST"])
@login_required
@role_required("admin")
def stock_import():
    f = request.files.get("file")
    mode = request.form.get("mode", "merge")  # merge or replace
    if not f or not f.filename:
        flash("Pick a CSV or Excel file first.", "warning")
        return redirect(url_for("portal_admin.stock"))

    fname = f.filename.lower()
    rows = []
    try:
        if fname.endswith(".xlsx") or fname.endswith(".xls"):
            from openpyxl import load_workbook
            wb = load_workbook(f, read_only=True, data_only=True)
            ws = wb.active
            for r in ws.iter_rows(values_only=True):
                rows.append(list(r))
        else:
            text = f.read().decode("utf-8-sig", errors="replace")
            reader = csv.reader(io.StringIO(text))
            for r in reader:
                rows.append(r)
    except Exception as e:
        flash(f"Could not read file: {e}", "danger")
        return redirect(url_for("portal_admin.stock"))

    if not rows:
        flash("File is empty.", "warning")
        return redirect(url_for("portal_admin.stock"))

    # Detect & skip header row (case-insensitive match on first column "name")
    if rows and str(rows[0][0] or "").strip().lower() == "name":
        rows = rows[1:]

    if mode == "replace":
        # Soft-replace: deactivate everything first, then re-add
        Stock.query.update({Stock.active: False})
        db.session.commit()

    def _num(v, default=0):
        if v is None or str(v).strip() == "":
            return default
        try:
            return float(v)
        except (TypeError, ValueError):
            return default

    def _int(v, default=0):
        return int(_num(v, default))

    added, updated, errors = 0, 0, []
    for i, r in enumerate(rows, start=2):  # +2 because spreadsheet row 1 is header
        if not r or not str(r[0] or "").strip():
            continue
        try:
            name        = str(r[0]).strip()
            category    = (str(r[1]).strip() if len(r) > 1 and r[1] else "") or None
            price       = _num(r[2] if len(r) > 2 else 0)
            cost        = _num(r[3] if len(r) > 3 else 0)
            bottle_qty  = _int(r[4] if len(r) > 4 else 0)
            pcs_per_btl = _int(r[5] if len(r) > 5 else 0)
            piece_qty   = _int(r[6] if len(r) > 6 else 0)
            piece_price = _num(r[7] if len(r) > 7 else 0)
            reorder     = _int(r[8] if len(r) > 8 else 0)

            existing = Stock.query.filter_by(name=name).first()
            if existing:
                existing.category        = category
                existing.unit_price      = price
                existing.cost_price      = cost
                existing.bottle_qty      = bottle_qty
                existing.pcs_per_bottle  = pcs_per_btl
                existing.piece_qty       = piece_qty
                existing.piece_price     = piece_price
                existing.reorder_level   = reorder
                existing.active          = True
                updated += 1
            else:
                db.session.add(Stock(
                    name=name, category=category,
                    unit_price=price, cost_price=cost,
                    bottle_qty=bottle_qty, pcs_per_bottle=pcs_per_btl,
                    piece_qty=piece_qty, piece_price=piece_price,
                    reorder_level=reorder, active=True,
                ))
                added += 1
        except Exception as e:
            errors.append(f"Row {i}: {e}")
            continue

    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        flash(f"Import failed during save: {e}", "danger")
        return redirect(url_for("portal_admin.stock"))

    audit("STOCK_IMPORT", f"added={added} updated={updated} mode={mode}")
    msg = f"Import done — added {added}, updated {updated}."
    if errors:
        msg += f" Skipped {len(errors)} bad row(s): " + "; ".join(errors[:5])
        if len(errors) > 5:
            msg += f" (+{len(errors)-5} more)"
        flash(msg, "warning")
    else:
        flash(msg, "success")
    return redirect(url_for("portal_admin.stock"))


# ═══════════════════════ LAB TEST RECORDS (admin) ═══════════════════
@bp.route("/test-records")
@login_required
@role_required("admin")
def test_records():
    """Every test: who, what, paid or not, and the uploaded PDF result."""
    show = request.args.get("show", "all")
    q = TestRecord.query
    if show == "paid":
        q = q.filter_by(is_paid=True)
    elif show == "unpaid":
        q = q.filter_by(is_paid=False)
    elif show == "results":
        q = q.filter(TestRecord.pdf_filename.isnot(None))
    records = q.order_by(TestRecord.created_at.desc()).all()
    total_paid = sum(r.price for r in TestRecord.query.filter_by(is_paid=True).all())
    counts = {
        "all": TestRecord.query.count(),
        "results": TestRecord.query.filter(TestRecord.pdf_filename.isnot(None)).count(),
        "unpaid": TestRecord.query.filter_by(is_paid=False).count(),
    }
    return render_template("portal/admin/test_records.html",
                           records=records, show=show, counts=counts,
                           total_paid=total_paid)


@bp.route("/test-records/<int:tid>/result.pdf")
@login_required
@role_required("admin")
def test_record_pdf(tid):
    from pathlib import Path
    from flask import send_from_directory
    rec = db.session.get(TestRecord, tid) or abort(404)
    if not rec.pdf_filename:
        abort(404)
    as_dl = request.args.get("dl") in ("1", "true", "yes")
    safe = "".join(c for c in f"{rec.patient.full_name}_{rec.test_name}"
                   if c.isalnum() or c in " _-").strip() or "report"
    ext = Path(rec.pdf_filename).suffix.lower() or ".pdf"
    return send_from_directory(current_app.config["PORTAL_TESTS_DIR"],
                               rec.pdf_filename, as_attachment=as_dl,
                               download_name=f"{safe}{ext}")


@bp.route("/services/load-default-tests", methods=["POST"])
@login_required
@role_required("admin")
def load_default_tests():
    """One-click: add the standard diagnostic tests (X-ray, scans, labs...).
    Safe to run repeatedly — existing names are skipped, never duplicated."""
    from .default_tests import seed_default_tests
    added = seed_default_tests(db, Service)
    audit("LOAD_DEFAULT_TESTS", f"added={added}")
    if added:
        flash(f"Added {added} standard diagnostic tests (X-ray, scans, lab tests). "
              "Edit prices or deactivate any you don't offer.", "success")
    else:
        flash("All standard tests are already in your list.", "info")
    return redirect(url_for("portal_admin.services"))


# ═══════════════════ STAFF ACTIVITY PROFILE (admin) ═════════════════
@bp.route("/staff/<int:uid>/activity")
@login_required
@role_required("admin")
def staff_activity(uid):
    """Everything a given nurse or doctor has handled: patients attended,
    tests recorded, visits — with dates."""
    from .models import Vital, Prescription, TestRecord
    staff = db.session.get(StaffUser, uid) or abort(404)

    # Visits where they were the nurse or the doctor
    if staff.role == "doctor":
        visits = Visit.query.filter_by(doctor_id=uid)
    elif staff.role == "nurse":
        visits = Visit.query.filter_by(nurse_id=uid)
    else:
        visits = Visit.query.filter(db.or_(Visit.nurse_id == uid,
                                           Visit.doctor_id == uid))
    visits = visits.order_by(Visit.visit_date.desc()).all()

    # Build activity rows (visits + tests + prescriptions), each with patient + date
    activity = []
    for v in visits:
        p = db.session.get(Patient, v.patient_id)
        activity.append({"type": "visit", "when": v.visit_date,
                         "patient": p, "patient_id": v.patient_id,
                         "detail": (v.complaint or "")[:80],
                         "status": v.status})
    # Tests they recorded/uploaded
    tests = TestRecord.query.filter_by(nurse_id=uid).order_by(TestRecord.created_at.desc()).all()
    for t in tests:
        activity.append({"type": "test", "when": t.result_at or t.created_at,
                         "patient": t.patient, "patient_id": t.patient_id,
                         "detail": t.test_name,
                         "abnormal": t.abnormal_count,
                         "paid": t.is_paid, "price": t.price,
                         "test_id": t.id, "has_pdf": bool(t.pdf_filename)})
    # Prescriptions they wrote (doctors)
    rxs = Prescription.query.filter_by(doctor_id=uid).order_by(Prescription.created_at.desc()).all()
    for rx in rxs:
        v = db.session.get(Visit, rx.visit_id) if rx.visit_id else None
        p = db.session.get(Patient, v.patient_id) if v else None
        activity.append({"type": "rx", "when": rx.created_at,
                         "patient": p, "patient_id": (p.id if p else None),
                         "detail": (rx.diagnosis or rx.prescription or "")[:80]})

    activity.sort(key=lambda x: x["when"] or datetime.min, reverse=True)

    # unique patients attended
    pids = {a["patient_id"] for a in activity if a.get("patient_id")}
    stats = {
        "visits": len(visits),
        "tests": len(tests),
        "prescriptions": len(rxs),
        "patients": len(pids),
    }
    return render_template("portal/admin/staff_activity.html",
                           staff=staff, activity=activity, stats=stats)


# ═══════════════════ PATIENT RECORDS EXPORT (admin) ═════════════════
@bp.route("/patients/full-records.<fmt>")
@login_required
@role_required("admin")
def patients_records_export(fmt):
    """Export ALL patients with their details, visits, prescriptions and
    tests. xlsx = multi-sheet workbook; csv = flat patient roster."""
    from .models import Vital, Prescription, TestRecord
    patients = Patient.query.order_by(Patient.full_name).all()

    if fmt == "xlsx":
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill
        except ImportError:
            fmt = "csv"

    if fmt == "xlsx":
        wb = Workbook()
        head_fill = PatternFill("solid", fgColor="174F31")
        def style_head(ws):
            for cell in ws[1]:
                cell.font = Font(bold=True, color="FFFFFF"); cell.fill = head_fill

        # Sheet 1 — Patients
        ws = wb.active; ws.title = "Patients"
        ws.append(["Code","Full name","Sex","Age","Phone","Address","Blood group",
                   "Genotype","Allergies","Chronic conditions","Registered"])
        for p in patients:
            ws.append([p.patient_code, p.full_name, p.sex or "", p.age or "",
                       p.phone or "", p.address or "", p.blood_group or "",
                       p.genotype or "", p.allergies or "", p.chronic_conditions or "",
                       p.created_at.strftime("%Y-%m-%d") if p.created_at else ""])
        style_head(ws)

        # Sheet 2 — Prescriptions (doctor diagnoses)
        ws2 = wb.create_sheet("Prescriptions")
        ws2.append(["Date","Patient","Diagnosis","Prescription","Doctor"])
        rxq = (db.session.query(Prescription, Patient.full_name, StaffUser.full_name)
               .join(Visit, Visit.id == Prescription.visit_id)
               .join(Patient, Patient.id == Visit.patient_id)
               .outerjoin(StaffUser, StaffUser.id == Prescription.doctor_id)
               .order_by(Prescription.created_at.desc()).all())
        for rx, pname, dname in rxq:
            ws2.append([rx.created_at.strftime("%Y-%m-%d %H:%M") if rx.created_at else "",
                        pname, rx.diagnosis or "", rx.prescription or "", dname or ""])
        style_head(ws2)

        # Sheet 3 — Tests
        ws3 = wb.create_sheet("Tests")
        ws3.append(["Date","Patient","Test","Price","Paid","Payment","Abnormal","By"])
        for t in TestRecord.query.order_by(TestRecord.created_at.desc()).all():
            ws3.append([t.created_at.strftime("%Y-%m-%d %H:%M") if t.created_at else "",
                        t.patient.full_name if t.patient else "", t.test_name,
                        t.price, "Yes" if t.is_paid else "No", t.payment_method or "",
                        t.abnormal_count if t.abnormal_count is not None else "",
                        t.nurse_name or ""])
        style_head(ws3)

        for sheet in wb.worksheets:
            for col in sheet.columns:
                width = max((len(str(c.value)) if c.value else 0) for c in col)
                sheet.column_dimensions[col[0].column_letter].width = min(width + 2, 45)

        buf = io.BytesIO(); wb.save(buf); buf.seek(0)
        from flask import send_file
        audit("PATIENTS_EXPORT", "fmt=xlsx")
        return send_file(buf, as_attachment=True,
            download_name=f"ajose_patient_records_{date.today().isoformat()}.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    # CSV fallback — flat roster
    out = io.StringIO(); w = csv.writer(out)
    w.writerow(["Code","Full name","Sex","Age","Phone","Blood group","Genotype","Registered"])
    for p in patients:
        w.writerow([p.patient_code, p.full_name, p.sex or "", p.age or "", p.phone or "",
                    p.blood_group or "", p.genotype or "",
                    p.created_at.strftime("%Y-%m-%d") if p.created_at else ""])
    resp = make_response(out.getvalue())
    resp.headers["Content-Type"] = "text/csv; charset=utf-8"
    resp.headers["Content-Disposition"] = f"attachment; filename=ajose_patients_{date.today().isoformat()}.csv"
    audit("PATIENTS_EXPORT", "fmt=csv")
    return resp


@bp.route("/patient/<int:pid>/file.pdf")
@login_required
@role_required("admin", "doctor", "nurse")
def patient_file_pdf(pid):
    """A printable PDF of one patient's full record: details, visits,
    vitals, prescriptions and tests."""
    from .models import Vital, Prescription, TestRecord
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.platypus import (SimpleDocTemplate, Table, TableStyle,
                                    Paragraph, Spacer)
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle

    p = db.session.get(Patient, pid) or abort(404)
    GREEN = colors.HexColor("#174f31"); GOLD = colors.HexColor("#c9a24a")
    styles = getSampleStyleSheet()
    H = ParagraphStyle("H", parent=styles["Title"], textColor=GREEN, fontSize=16)
    sub = ParagraphStyle("s", parent=styles["Normal"], textColor=GOLD, fontSize=9)
    sec = ParagraphStyle("sec", parent=styles["Heading2"], textColor=GREEN, fontSize=12)
    small = ParagraphStyle("sm", parent=styles["Normal"], fontSize=8)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, title=f"Patient file — {p.full_name}",
                            topMargin=14*mm, bottomMargin=14*mm,
                            leftMargin=14*mm, rightMargin=14*mm)
    cname = get_setting("clinic_name", current_app.config.get("PORTAL_CLINIC_NAME","AJOSE Herbal Care"))
    story = [Paragraph(cname, H),
             Paragraph(get_setting("receipt_motto","Trusted Herbal Care for Total Wellness"), sub),
             Spacer(1, 8), Paragraph(f"Patient File — {p.full_name}", sec),
             Paragraph(f"Code {p.patient_code} · {p.sex or '—'} · "
                       f"{p.age or '—'} yrs · {p.phone or '—'}", small),
             Spacer(1, 4)]
    bg = []
    if p.blood_group: bg.append(f"Blood group: {p.blood_group}")
    if p.genotype: bg.append(f"Genotype: {p.genotype}")
    if p.allergies: bg.append(f"Allergies: {p.allergies}")
    if p.chronic_conditions: bg.append(f"Chronic: {p.chronic_conditions}")
    if bg:
        story.append(Paragraph(" · ".join(bg), small))
    story.append(Spacer(1, 10))

    # Prescriptions
    rxs = (db.session.query(Prescription, StaffUser.full_name)
           .join(Visit, Visit.id == Prescription.visit_id)
           .outerjoin(StaffUser, StaffUser.id == Prescription.doctor_id)
           .filter(Visit.patient_id == pid)
           .order_by(Prescription.created_at.desc()).all())
    story.append(Paragraph("Doctor's Prescriptions &amp; Diagnoses", sec))
    if rxs:
        data = [["Date","Diagnosis","Prescription","Doctor"]]
        for rx, dname in rxs:
            data.append([rx.created_at.strftime("%d %b %Y") if rx.created_at else "",
                         Paragraph(rx.diagnosis or "—", small),
                         Paragraph(rx.prescription or "—", small), dname or "—"])
        t = Table(data, colWidths=[22*mm, 55*mm, 65*mm, 30*mm], repeatRows=1)
        t.setStyle(TableStyle([
            ("BACKGROUND",(0,0),(-1,0),GREEN),("TEXTCOLOR",(0,0),(-1,0),colors.white),
            ("FONTSIZE",(0,0),(-1,-1),8),("GRID",(0,0),(-1,-1),0.4,colors.HexColor("#ccc")),
            ("VALIGN",(0,0),(-1,-1),"TOP")]))
        story.append(t)
    else:
        story.append(Paragraph("No prescriptions on record.", small))
    story.append(Spacer(1, 10))

    # Tests
    tests = TestRecord.query.filter_by(patient_id=pid).order_by(TestRecord.created_at.desc()).all()
    story.append(Paragraph("Tests &amp; Results", sec))
    if tests:
        data = [["Date","Test","Price","Paid","Abnormal","By"]]
        for tr in tests:
            data.append([tr.created_at.strftime("%d %b %Y") if tr.created_at else "",
                         Paragraph(tr.test_name, small), f"{tr.price:,.0f}",
                         "Yes" if tr.is_paid else "No",
                         str(tr.abnormal_count) if tr.abnormal_count is not None else "—",
                         tr.nurse_name or "—"])
        t = Table(data, colWidths=[22*mm,55*mm,22*mm,16*mm,20*mm,35*mm], repeatRows=1)
        t.setStyle(TableStyle([
            ("BACKGROUND",(0,0),(-1,0),GREEN),("TEXTCOLOR",(0,0),(-1,0),colors.white),
            ("FONTSIZE",(0,0),(-1,-1),8),("GRID",(0,0),(-1,-1),0.4,colors.HexColor("#ccc")),
            ("VALIGN",(0,0),(-1,-1),"TOP")]))
        story.append(t)
    else:
        story.append(Paragraph("No tests on record.", small))

    story.append(Spacer(1, 14))
    story.append(Paragraph(f"Generated {datetime.now().strftime('%d %b %Y, %H:%M')} · "
                           f"Ajose health App", small))
    doc.build(story)
    buf.seek(0)
    from flask import send_file
    audit("PATIENT_FILE_PDF", f"patient={pid}")
    return send_file(buf, as_attachment=True,
                     download_name=f"{p.full_name.replace(' ','_')}_file.pdf",
                     mimetype="application/pdf")


# ── New devices: the admin approves a device so staff can start working. This page
# shows waiting/approved devices only. It never shows or mentions blocking. ──
@bp.route("/devices", methods=["GET", "POST"])
@login_required
@role_required("admin")
def devices():
    from flask import render_template_string
    from .cloud import cloud_configured, _cloud_post
    from . import activation as act
    note = ""
    if request.method == "POST":
        did = (request.form.get("id") or "").strip()
        nm = (request.form.get("name") or "")
        kd = (request.form.get("kind") or "")
        if did and cloud_configured():
            try:
                code = act.until_code(did, act.ENDLESS)
                _cloud_post("approve", {"id": did, "until": act.ENDLESS, "code": code,
                                        "name": nm, "kind": kd}, timeout=15)
                note = "Device approved."
            except Exception:
                note = "Could not approve right now. Try again."
        return redirect(url_for("portal_admin.devices", note=note))
    note = request.args.get("note", "")
    rows = []
    if cloud_configured():
        try:
            j = _cloud_post("approvals", {}, timeout=15)
            if j.get("ok"):
                rows = j.get("devices", [])
        except Exception:
            pass
    import time as _t
    for d in rows:
        try:
            ms = int(d.get("last", 0))
            d["seen"] = _t.strftime("%d %b %Y, %I:%M %p", _t.localtime(ms / 1000)) if ms else "—"
        except Exception:
            d["seen"] = "—"
        d["until_text"] = act.date_text(int(d.get("until", act.ENDLESS))) if d.get("approved") else ""
    rows.sort(key=lambda d: (d.get("approved", False), -int(d.get("last", 0) or 0)))
    return render_template_string(_DEVICES_HTML, rows=rows, note=note)


_DEVICES_HTML = """
{% extends "portal/base.html" %}
{% block content %}
<h2 style="margin:.2rem 0 1rem">New devices</h2>
{% if note %}<div style="background:#e8f5e9;border:1px solid #bfe3c6;padding:.6rem .9rem;border-radius:8px;margin-bottom:1rem">{{ note }}</div>{% endif %}
<p style="color:#555">Approve a device so it can be used. New devices wait here until you approve them.</p>
<div style="overflow:auto">
<table style="width:100%;border-collapse:collapse">
<thead><tr style="text-align:left;border-bottom:2px solid #15804A">
<th style="padding:.5rem">Device</th><th style="padding:.5rem">Type</th>
<th style="padding:.5rem">Number</th><th style="padding:.5rem">Last seen</th>
<th style="padding:.5rem">Status</th><th style="padding:.5rem"></th></tr></thead>
<tbody>
{% for d in rows %}
<tr style="border-bottom:1px solid #eee">
<td style="padding:.5rem">{{ d.name or "AJOSE device" }}</td>
<td style="padding:.5rem;text-transform:capitalize">{{ d.kind or "—" }}</td>
<td style="padding:.5rem;font-family:monospace">{{ d.id }}</td>
<td style="padding:.5rem">{{ d.seen }}</td>
<td style="padding:.5rem">
  {% if d.approved %}<span style="color:#15804A;font-weight:700">Approved</span>
    {% if d.until_text and d.until_text != 'no end date' %}<br><small style="color:#888">until {{ d.until_text }}</small>{% endif %}
  {% else %}<span style="color:#c77800;font-weight:700">Waiting</span>{% endif %}
</td>
<td style="padding:.5rem">
  {% if not d.approved %}
  <form method="post" style="margin:0">
    <input type="hidden" name="id" value="{{ d.id }}">
    <input type="hidden" name="name" value="{{ d.name }}">
    <input type="hidden" name="kind" value="{{ d.kind }}">
    <button type="submit" style="background:#15804A;color:#fff;border:0;border-radius:8px;padding:.45rem .9rem;font-weight:700">Approve</button>
  </form>
  {% endif %}
</td>
</tr>
{% else %}
<tr><td colspan="6" style="padding:1rem;color:#888">No devices yet. A device appears here the first time it opens while online.</td></tr>
{% endfor %}
</tbody></table></div>
{% endblock %}
"""
