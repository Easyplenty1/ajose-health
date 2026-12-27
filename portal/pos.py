"""POS blueprint — cashier dashboard, billing queue, walk-in sales, receipts."""
from datetime import date, datetime
from flask import (Blueprint, render_template, request, redirect, url_for,
                   flash, jsonify, current_app, g)
from flask_login import login_required, current_user
from sqlalchemy import func, or_

from .models import (db, Stock, Service, Sale, SaleItem, Visit, Patient,
                     Prescription, StaffUser)
from .utils import role_required, audit, gen_receipt_no, money

bp = Blueprint("portal_pos", __name__)


# ── Offline idempotency (JSON-aware, for queued sales) ──────────────────
# A sale captured on the phone while offline carries a one-time "_idem" token
# in its JSON body. On a later send the PC sees the token and never rings the
# same sale twice.
def _pos_idem_token():
    tok = (request.form.get("_idem") or "").strip()
    if not tok:
        j = request.get_json(silent=True)
        if isinstance(j, dict):
            tok = (j.get("_idem") or "").strip()
    return tok


@bp.before_request
def _pos_idem_check():
    if request.method == "POST":
        tok = _pos_idem_token()
        if tok:
            from .models import IdemKey
            try:
                if db.session.get(IdemKey, tok):
                    # already rung on a previous (maybe half-finished) send
                    return jsonify(ok=True, duplicate=True), 200
            except Exception:
                db.session.rollback()
            g._idem_token = tok


@bp.after_request
def _pos_idem_store(resp):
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


# ─────────────────── DASHBOARD ─────────────────────────────────────
@bp.route("/")
@login_required
@role_required("admin", "cashier")
def dashboard():
    today = date.today()
    # Today's totals for this cashier
    n_sales = db.session.query(func.count(Sale.id)).filter(
        Sale.cashier_id == current_user.id,
        func.date(Sale.created_at) == today).scalar() or 0
    revenue = db.session.query(func.coalesce(func.sum(Sale.total), 0)).filter(
        Sale.cashier_id == current_user.id,
        func.date(Sale.created_at) == today).scalar() or 0

    waiting = Visit.query.filter_by(status="WAITING_CASHIER").order_by(Visit.id).count()

    recent = Sale.query.filter(
        Sale.cashier_id == current_user.id,
        func.date(Sale.created_at) == today
    ).order_by(Sale.id.desc()).limit(20).all()

    # Last 7 days (this cashier) for the mini performance bars
    from datetime import timedelta
    start7 = today - timedelta(days=6)
    rows7 = db.session.query(
        func.date(Sale.created_at),
        func.coalesce(func.sum(Sale.total), 0),
        func.count(Sale.id)
    ).filter(
        Sale.cashier_id == current_user.id,
        func.date(Sale.created_at) >= start7
    ).group_by(func.date(Sale.created_at)).all()
    bymap = {str(d): (float(t or 0), int(c or 0)) for d, t, c in rows7}
    series7 = []
    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        tot, cnt = bymap.get(d.isoformat(), (0.0, 0))
        series7.append({"label": d.strftime("%a"), "total": tot, "count": cnt})
    week_revenue = sum(s["total"] for s in series7)
    week_sales = sum(s["count"] for s in series7)
    max7 = max([s["total"] for s in series7] + [1])

    # What's available to sell (cashier sells stock only — services moved to nurse)
    from .models import Stock
    sellable_stock = Stock.query.filter(
        Stock.active == True,
        db.or_(Stock.bottle_qty > 0, Stock.piece_qty > 0)
    ).order_by(Stock.name).limit(50).all()

    return render_template("portal/pos/dashboard.html",
                           n_sales=n_sales, revenue=revenue,
                           waiting=waiting, recent=recent,
                           sellable_stock=sellable_stock,
                           series7=series7, week_revenue=week_revenue,
                           week_sales=week_sales, max7=max7)


# ─────────────────── PENDING PRESCRIPTIONS (from doctor/admin) ──────
@bp.route("/prescriptions")
@login_required
@role_required("admin", "cashier")
def rx_pending():
    rxs = (Prescription.query.filter_by(status="WAITING_CASHIER")
           .order_by(Prescription.id.desc()).all())
    rows = []
    for rx in rxs:
        v = db.session.get(Visit, rx.visit_id)
        patient = v.patient if v else None
        doc = db.session.get(StaffUser, rx.doctor_id) if rx.doctor_id else None
        total = sum((i.qty or 0) * (i.unit_price or 0) for i in rx.items)
        rows.append({"rx": rx, "patient": patient, "doctor": doc,
                     "total": total, "count": len(rx.items)})
    return render_template("portal/pos/rx_pending.html", rows=rows)


@bp.route("/prescription/<int:rid>")
@login_required
@role_required("admin", "cashier")
def rx_checkout(rid):
    rx = db.session.get(Prescription, rid)
    if not rx:
        flash("Prescription not found.", "danger")
        return redirect(url_for("portal_pos.rx_pending"))
    if rx.status != "WAITING_CASHIER":
        flash("This prescription has already been processed.", "warning")
        return redirect(url_for("portal_pos.rx_pending"))
    v = db.session.get(Visit, rx.visit_id)
    patient = v.patient if v else None
    doc = db.session.get(StaffUser, rx.doctor_id) if rx.doctor_id else None
    items = []
    for i in rx.items:
        s = db.session.get(Stock, i.stock_id) if i.stock_id else None
        avail = f"{(s.bottle_qty or 0)} btl / {(s.piece_qty or 0)} pcs" if s else "—"
        # Prices for each unit so the cashier can switch unit and see the right
        # figure. Falls back to the prescribed price when there is no stock row.
        bottle_price = float(s.unit_price or 0) if s else float(i.unit_price or 0)
        piece_price = float(s.piece_price or 0) if s else float(i.unit_price or 0)
        items.append({
            "it": i,
            "subtotal": (i.qty or 0) * (i.unit_price or 0),
            "avail": avail,
            "bottle_price": bottle_price,
            "piece_price": piece_price,
            "splittable": bool(s.splittable) if s else False,
            "bottle_qty": (s.bottle_qty or 0) if s else 0,
            "piece_qty": (s.piece_qty or 0) if s else 0,
            "pcs": max(int(s.pcs_per_bottle or 1), 1) if s else 1,
        })
    total = sum(x["subtotal"] for x in items)
    return render_template("portal/pos/rx_checkout.html",
                           rx=rx, patient=patient, doctor=doc, items=items, total=total)


@bp.route("/prescription/<int:rid>/pay", methods=["POST"])
@login_required
@role_required("admin", "cashier")
def rx_pay(rid):
    rx = db.session.get(Prescription, rid)
    if not rx:
        flash("Prescription not found.", "danger")
        return redirect(url_for("portal_pos.rx_pending"))
    if rx.status != "WAITING_CASHIER":
        flash("This prescription has already been processed.", "warning")
        return redirect(url_for("portal_pos.rx_pending"))
    payment = (request.form.get("payment_method") or "CASH").upper()

    # Read the cashier's adjustments (qty and unit per line). They may lower or
    # raise a quantity, switch Bottle/Piece, or set 0 to leave a drug out.
    adj = {}
    for i in rx.items:
        s = db.session.get(Stock, i.stock_id) if i.stock_id else None
        raw_q = request.form.get(f"qty_{i.id}")
        try:
            qty = int(raw_q)
        except (TypeError, ValueError):
            qty = i.qty or 0
        if qty < 0:
            qty = 0
        unit = (request.form.get(f"unit_{i.id}") or i.unit or "BOTTLE").upper()
        if unit not in ("BOTTLE", "PIECE"):
            unit = "BOTTLE"
        if unit == "PIECE" and s and not s.splittable:   # cannot split this drug
            unit = "BOTTLE"
        if s:
            price = float(s.piece_price or 0) if unit == "PIECE" else float(s.unit_price or 0)
        else:
            price = float(i.unit_price or 0)
        adj[i.id] = {"qty": qty, "unit": unit, "price": price, "s": s}

    # Stock check (only lines actually being sold)
    for i in rx.items:
        a = adj[i.id]; s = a["s"]
        if a["qty"] <= 0 or not s:
            continue
        pcs = max(int(s.pcs_per_bottle or 1), 1)
        if a["unit"] == "PIECE":
            obtainable = (s.piece_qty or 0) + (s.bottle_qty or 0) * pcs
            if a["qty"] > obtainable:
                flash(f"Not enough stock for {s.name}.", "danger")
                return redirect(url_for("portal_pos.rx_checkout", rid=rid))
        elif a["qty"] > (s.bottle_qty or 0):
            flash(f"Not enough bottles for {s.name}.", "danger")
            return redirect(url_for("portal_pos.rx_checkout", rid=rid))

    sell = [i for i in rx.items if adj[i.id]["qty"] > 0]
    if not sell:
        flash("Nothing to sell: every quantity is 0.", "warning")
        return redirect(url_for("portal_pos.rx_checkout", rid=rid))

    total = sum(adj[i.id]["qty"] * adj[i.id]["price"] for i in sell)
    receipt_no = gen_receipt_no()
    sale = Sale(visit_id=rx.visit_id, cashier_id=current_user.id, total=total,
                payment_method=payment, receipt_no=receipt_no)
    if payment == "CASH":
        sale.cash_paid = total
    elif payment == "TRANSFER":
        sale.transfer_paid = total
    elif payment in ("CARD", "POS"):
        sale.card_paid = total
    db.session.add(sale)
    db.session.flush()

    for i in sell:
        a = adj[i.id]; s = a["s"]; qty = a["qty"]; unit = a["unit"]; price = a["price"]
        pcs = max(int(s.pcs_per_bottle or 1), 1) if s else 1
        name = i.drug_name + (f" ({i.dosage})" if i.dosage else "")
        if s:
            cost = (float(s.cost_price or 0) / pcs) if unit == "PIECE" else float(s.cost_price or 0)
        else:
            cost = 0.0
        db.session.add(SaleItem(
            sale_id=sale.id, item_type="STOCK", item_id=(s.id if s else 0),
            kind=unit, name=name, qty=qty, unit_price=price,
            cost_price=cost, subtotal=qty * price))
        if s:
            if unit == "PIECE":
                while (s.piece_qty or 0) < qty and (s.bottle_qty or 0) > 0:
                    s.bottle_qty -= 1
                    s.piece_qty = (s.piece_qty or 0) + pcs
                s.piece_qty -= qty
            else:
                s.bottle_qty -= qty

    # Record what was actually dispensed on every line (including the 0 ones),
    # so the doctor and admin can see where the prescription was adjusted.
    for i in rx.items:
        a = adj[i.id]
        i.dispensed_qty = a["qty"]
        i.dispensed_unit = a["unit"]
        i.dispensed_unit_price = a["price"]

    rx.status = "PAID"
    rx.sale_id = sale.id
    rx.paid_at = datetime.utcnow()
    v = db.session.get(Visit, rx.visit_id)
    if v:
        v.status = "COMPLETED"
        v.cashier_id = current_user.id
        v.total_paid = total
    db.session.commit()
    audit("RX_PAID", f"rx={rid} sale={sale.id} total={total}")
    return redirect(url_for("portal_pos.receipt", sid=sale.id))


# ─────────────────── BILLING QUEUE ─────────────────────────────────
@bp.route("/queue")
@login_required
@role_required("admin", "cashier")
def queue():
    visits = db.session.query(Visit, Patient, Prescription, StaffUser).outerjoin(
        Patient, Patient.id == Visit.patient_id
    ).outerjoin(Prescription, Prescription.visit_id == Visit.id
    ).outerjoin(StaffUser, StaffUser.id == Visit.doctor_id
    ).filter(Visit.status == "WAITING_CASHIER").order_by(Visit.id).all()
    return render_template("portal/pos/queue.html", visits=visits)


# ─────────────────── CART (walk-in or visit) ───────────────────────
@bp.route("/cart")
@bp.route("/cart/visit/<int:vid>")
@login_required
@role_required("admin", "cashier")
def cart(vid=None):
    visit = None
    patient_label = "Walk-in"
    if vid:
        visit = db.session.get(Visit, vid)
        if not visit:
            flash("Visit not found.", "danger")
            return redirect(url_for("portal_pos.dashboard"))
        if visit.patient:
            patient_label = f"{visit.patient.full_name} ({visit.patient.patient_code})"

    # Count parked carts belonging to this cashier for the badge
    from .models import ParkedCart
    parked_count = ParkedCart.query.filter_by(cashier_id=current_user.id).count()

    # If ?resume=<id> is present, load that parked cart's items and delete the parked row
    resume_cart = None
    rid = request.args.get("resume")
    if rid:
        try:
            pc = db.session.get(ParkedCart, int(rid))
            if pc and pc.cashier_id == current_user.id:
                import json as _json
                resume_cart = {"label": pc.label,
                               "items": _json.loads(pc.items_json or "[]"),
                               "total": pc.total}
                db.session.delete(pc)
                db.session.commit()
        except (ValueError, TypeError):
            pass

    return render_template("portal/pos/cart.html",
                           visit=visit, patient_label=patient_label, vid=vid,
                           parked_count=parked_count, resume_cart=resume_cart)


@bp.route("/cart/park", methods=["POST"])
@login_required
@role_required("admin", "cashier")
def park_cart():
    """Save the current cart under a label so the cashier can help another
    customer, then resume this one later."""
    from .models import ParkedCart
    import json as _json
    data = request.get_json(silent=True) or {}
    label = (data.get("label") or "").strip()
    items = data.get("items") or []
    total = float(data.get("total") or 0)
    if not label:
        return jsonify(ok=False, error="Label is required."), 400
    if not items:
        return jsonify(ok=False, error="Cart is empty."), 400
    pc = ParkedCart(cashier_id=current_user.id, label=label,
                    items_json=_json.dumps(items), total=total)
    db.session.add(pc)
    db.session.commit()
    return jsonify(ok=True, id=pc.id)


@bp.route("/parked")
@login_required
@role_required("admin", "cashier")
def parked_carts():
    """List all parked carts for this cashier."""
    from .models import ParkedCart
    rows = ParkedCart.query.filter_by(cashier_id=current_user.id
        ).order_by(ParkedCart.created_at.desc()).all()
    return render_template("portal/pos/parked_carts.html", rows=rows)


@bp.route("/parked/<int:pid>/delete", methods=["POST"])
@login_required
@role_required("admin", "cashier")
def parked_cart_delete(pid):
    from .models import ParkedCart
    pc = db.session.get(ParkedCart, pid)
    if pc and pc.cashier_id == current_user.id:
        db.session.delete(pc)
        db.session.commit()
        flash(f"Parked cart '{pc.label}' discarded.", "success")
    return redirect(url_for("portal_pos.parked_carts"))


@bp.route("/checkout", methods=["POST"])
@login_required
@role_required("admin", "cashier")
def checkout():
    """JSON checkout from the cart page."""
    data = request.get_json(silent=True) or {}
    items = data.get("items") or []
    payment = data.get("payment_method") or "CASH"
    visit_id = data.get("visit_id") or None
    # Split-payment amounts (all optional; defaults to 0)
    cash_paid     = float(data.get("cash_paid") or 0)
    transfer_paid = float(data.get("transfer_paid") or 0)
    card_paid     = float(data.get("card_paid") or 0)
    pos_paid      = float(data.get("pos_paid") or 0)
    change_given  = float(data.get("change_given") or 0)

    if not items:
        return jsonify(ok=False, error="Cart is empty."), 400

    # First, compute totals across the cart for each stock item, so a single
    # item appearing in multiple cart rows (e.g. 1 bottle + 5 pieces) is
    # validated against the same stock pool.
    stock_demand = {}  # stock_id -> {"bottle": int, "piece": int}
    try:
        for it in items:
            if it.get("type") == "STOCK":
                sid = int(it["id"])
                k = "piece" if it.get("kind") == "PIECE" else "bottle"
                stock_demand.setdefault(sid, {"bottle": 0, "piece": 0})
                stock_demand[sid][k] += int(it["qty"])
    except (KeyError, ValueError, TypeError) as e:
        return jsonify(ok=False, error=f"Invalid cart: {e}"), 400

    # Validate stock availability — pieces can be obtained by breaking bottles
    for sid, dem in stock_demand.items():
        s = db.session.get(Stock, sid)
        if not s or not s.active:
            return jsonify(ok=False, error=f"Stock item {sid} not found."), 400
        pcs_per_btl = max(int(s.pcs_per_bottle or 1), 1)
        bottles_needed_for_pieces = 0
        if dem["piece"] > (s.piece_qty or 0):
            shortfall = dem["piece"] - (s.piece_qty or 0)
            bottles_needed_for_pieces = (shortfall + pcs_per_btl - 1) // pcs_per_btl
        total_bottles_needed = dem["bottle"] + bottles_needed_for_pieces
        if total_bottles_needed > (s.bottle_qty or 0):
            total_pieces_obtainable = (s.piece_qty or 0) + \
                max((s.bottle_qty or 0) - dem["bottle"], 0) * pcs_per_btl
            return jsonify(ok=False,
                error=(f"Not enough stock for {s.name}. "
                       f"In hand: {s.bottle_qty} bottles + {s.piece_qty} pieces. "
                       f"Customer asked for {dem['bottle']} bottles + {dem['piece']} pieces. "
                       f"At {pcs_per_btl} pcs/bottle, max sellable in pieces: "
                       f"{total_pieces_obtainable}.")), 400

    total = 0.0
    rows = []
    try:
        for it in items:
            qty = int(it["qty"])
            if qty <= 0:
                raise ValueError("qty must be positive")
            kind = it["type"]
            iid  = int(it["id"])
            sub_kind = it.get("kind")
            if kind == "STOCK":
                s = db.session.get(Stock, iid)
                if sub_kind == "PIECE":
                    price = float(s.piece_price or 0)
                    cost  = float(s.cost_price or 0) / max(s.pcs_per_bottle or 1, 1)
                    name  = f"{s.name} (piece)"
                else:
                    price = float(s.unit_price or 0)
                    cost  = float(s.cost_price or 0)
                    name  = s.name
            elif kind == "SERVICE":
                sv = db.session.get(Service, iid)
                if not sv or not sv.active:
                    return jsonify(ok=False, error=f"Service {iid} not found."), 400
                price = float(sv.price)
                cost  = 0.0
                name  = sv.name
            else:
                return jsonify(ok=False, error=f"Unknown item type {kind}"), 400
            sub = qty * price
            total += sub
            rows.append((kind, iid, name, qty, price, cost, sub, sub_kind))
    except (KeyError, ValueError, TypeError) as e:
        return jsonify(ok=False, error=f"Invalid cart: {e}"), 400

    # If SPLIT payment, validate the amounts add up to the total (allow 0.01 tolerance)
    if payment == "SPLIT":
        paid_sum = cash_paid + transfer_paid + card_paid + pos_paid
        # customer may pay more than total (cash overpayment) → change_given
        if paid_sum + 0.01 < total:
            return jsonify(ok=False,
                error=(f"Split payment ({paid_sum:,.2f}) is less than total "
                       f"({total:,.2f}). Short by {total - paid_sum:,.2f}.")), 400
        if paid_sum > total + 0.01:
            # overpaid — auto-compute change if not provided
            if change_given == 0:
                change_given = paid_sum - total
    else:
        # Single-method payment: still populate the matching column for reporting
        if payment == "CASH":       cash_paid = total
        elif payment == "TRANSFER": transfer_paid = total
        elif payment == "CARD":     card_paid = total
        elif payment == "POS":      pos_paid = total

    receipt_no = gen_receipt_no()
    sale = Sale(visit_id=visit_id, cashier_id=current_user.id,
                total=total, payment_method=payment, receipt_no=receipt_no,
                cash_paid=cash_paid, transfer_paid=transfer_paid,
                card_paid=card_paid, pos_paid=pos_paid,
                change_given=change_given)
    db.session.add(sale)
    db.session.flush()

    bottles_broken_log = {}   # for the audit message: stock_id -> count
    for kind, iid, name, qty, price, cost, sub, sub_kind in rows:
        db.session.add(SaleItem(
            sale_id=sale.id, item_type=kind, item_id=iid,
            kind=sub_kind if kind == "STOCK" else None,
            name=name, qty=qty, unit_price=price,
            cost_price=cost, subtotal=sub,
        ))
        if kind == "STOCK":
            s = db.session.get(Stock, iid)
            pcs_per_btl = max(int(s.pcs_per_bottle or 1), 1)
            if sub_kind == "PIECE":
                # Break bottles automatically if pieces in stock are not enough
                while (s.piece_qty or 0) < qty and (s.bottle_qty or 0) > 0:
                    s.bottle_qty -= 1
                    s.piece_qty = (s.piece_qty or 0) + pcs_per_btl
                    bottles_broken_log[iid] = bottles_broken_log.get(iid, 0) + 1
                s.piece_qty -= qty
            else:
                s.bottle_qty -= qty

    if visit_id:
        v = db.session.get(Visit, visit_id)
        if v:
            v.status = "COMPLETED"
            v.cashier_id = current_user.id
            v.total_paid = total

    db.session.commit()
    msg = f"receipt={receipt_no} total={total} visit={visit_id}"
    if bottles_broken_log:
        msg += " auto_broken=" + ",".join(f"{k}:{v}" for k, v in bottles_broken_log.items())
    audit("SALE", msg)

    return jsonify(ok=True,
                   receipt_url=url_for("portal_pos.receipt", sid=sale.id),
                   sale_id=sale.id)


@bp.route("/receipt/<int:sid>")
@login_required
def receipt(sid):
    sale = db.session.get(Sale, sid) or _abort()
    # Cashier can only view receipts they made; admin/nurse can view any.
    if (current_user.role == "cashier"
            and sale.cashier_id is not None
            and sale.cashier_id != current_user.id):
        from flask import abort
        abort(403)
    # Log every re-print for the audit trail (skip if this is the very first
    # view immediately after checkout — only log when accessed later)
    from datetime import datetime, timedelta
    if sale.created_at and datetime.utcnow() - sale.created_at > timedelta(minutes=2):
        audit("RECEIPT_REPRINT",
              f"receipt={sale.receipt_no} sale_id={sale.id} role={current_user.role}",
              user_id=current_user.id)
    # If this sale came from a prescription the cashier adjusted, list the
    # changes so the doctor/admin can see prescribed vs dispensed.
    rx_changes = []
    rx = Prescription.query.filter_by(sale_id=sale.id).first()
    if rx:
        for i in rx.items:
            dq = i.dispensed_qty if i.dispensed_qty is not None else i.qty
            du = (i.dispensed_unit or i.unit or "BOTTLE")
            if dq != (i.qty or 0) or du != (i.unit or "BOTTLE"):
                rx_changes.append({
                    "name": i.drug_name,
                    "from": f"{i.qty or 0} {'piece(s)' if i.unit=='PIECE' else 'bottle(s)'}",
                    "to": f"{dq} {'piece(s)' if du=='PIECE' else 'bottle(s)'}",
                })
    return render_template("portal/pos/receipt.html", sale=sale, rx_changes=rx_changes,
                           now=datetime.utcnow(), current_time=datetime.utcnow())


@bp.route("/receipt/<int:sid>/qr.png")
@login_required
def receipt_qr(sid):
    """Generate a QR code PNG for the receipt. Encodes a vCard so scanning
    with any phone camera shows clinic info (name, address, phone, etc.)
    and offers to save it as a contact. Works fully offline."""
    sale = db.session.get(Sale, sid) or _abort()
    if (current_user.role == "cashier"
            and sale.cashier_id is not None
            and sale.cashier_id != current_user.id):
        from flask import abort
        abort(403)
    try:
        import qrcode, io
        from .utils import get_setting
        # Build a vCard with clinic info — scanned by any phone camera and
        # the user can tap "Add to contacts" or "Open in maps"
        name   = get_setting("clinic_name") or current_app.config.get("PORTAL_CLINIC_NAME", "")
        addr   = get_setting("clinic_address") or current_app.config.get("PORTAL_CLINIC_ADDRESS", "")
        phone  = get_setting("clinic_phone") or current_app.config.get("PORTAL_CLINIC_PHONE", "")
        email  = get_setting("clinic_email") or current_app.config.get("PORTAL_CLINIC_EMAIL", "")
        # Strip whitespace, build vCard (works on iOS & Android cameras)
        vcard = ("BEGIN:VCARD\n"
                 "VERSION:3.0\n"
                 f"FN:{name}\n"
                 f"ORG:{name}\n"
                 f"TEL;TYPE=WORK,VOICE:{phone}\n"
                 f"EMAIL;TYPE=WORK:{email}\n"
                 f"ADR;TYPE=WORK:;;{addr};;;;\n"
                 f"NOTE:Receipt #{sale.receipt_no} - {sale.created_at.strftime('%Y-%m-%d %H:%M')}\n"
                 "END:VCARD")
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=8, border=2,
        )
        qr.add_data(vcard)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        from flask import send_file
        return send_file(buf, mimetype="image/png",
                         download_name=f"qr_{sale.receipt_no}.png")
    except Exception as e:
        print(f"[QR] generation failed: {e}")
        # Send a 1x1 transparent fallback so img tag doesn't show broken icon
        from flask import Response
        png_1x1 = (b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00'
                   b'\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00'
                   b'\x00\rIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00'
                   b'\x00\x00\x00IEND\xaeB`\x82')
        return Response(png_1x1, mimetype="image/png")


# ──────────── CASHIER: MY SALES (own receipts only, any date) ────────────
@bp.route("/my-sales")
@login_required
@role_required("cashier", "admin")
def my_sales():
    """A cashier sees their own receipts with a date filter + reprint."""
    from datetime import date as _d
    from sqlalchemy import desc
    d_from = request.args.get("from") or _d.today().replace(day=1).isoformat()
    d_to   = request.args.get("to")   or _d.today().isoformat()
    pay    = (request.args.get("pay") or "").strip().upper()

    q = Sale.query.filter(Sale.cashier_id == current_user.id,
                          func.date(Sale.created_at) >= d_from,
                          func.date(Sale.created_at) <= d_to)
    if pay in ("CASH", "TRANSFER", "CARD", "POS"):
        q = q.filter(Sale.payment_method == pay)
    rows = q.order_by(desc(Sale.created_at)).limit(2000).all()

    total = sum(s.total for s in rows)
    services_total = sum(it.subtotal for s in rows for it in s.items
                          if it.item_type == "SERVICE")
    stock_total = sum(it.subtotal for s in rows for it in s.items
                       if it.item_type == "STOCK")
    # refunds given on these receipts, and the net after refunds
    refunds_total = sum(r.total for s in rows for r in s.returns)
    net_total = round(total - refunds_total, 2)

    return render_template("portal/pos/my_sales.html",
                           rows=rows, d_from=d_from, d_to=d_to, pay=pay,
                           total=total, services_total=services_total,
                           stock_total=stock_total,
                           refunds_total=refunds_total, net_total=net_total)


def _abort():
    from flask import abort
    abort(404)


# ──────────────────── RETURNS (same day, cashier) ────────────────────
def _returned_qty(sale):
    """sale_item_id -> quantity already returned on this receipt."""
    out = {}
    for r in sale.returns:
        for ri in r.items:
            out[ri.sale_item_id] = out.get(ri.sale_item_id, 0) + ri.qty
    return out


def _notify_admins_of_return(ret, sale, picked):
    """Message every admin (except whoever did it) about a return, so the
    admin is always notified. Falls back silently if messaging is unavailable."""
    try:
        from .models import Message, StaffUser
        items_txt = ", ".join(f"{q}x {it.name}" for it, q in picked)
        body = (f"RETURN {ret.return_no}: {money(ret.total)} refunded "
                f"({ret.refund_method.title()}) on receipt {sale.receipt_no}. "
                f"Items: {items_txt}. Reason: {ret.reason or '-'}. "
                f"By {current_user.full_name}.")
        admins = StaffUser.query.filter_by(role="admin", active=True).all()
        for a in admins:
            if a.id == current_user.id:
                continue   # the admin who did it already knows
            db.session.add(Message(sender_id=current_user.id, recipient_id=a.id,
                                   body=body))
        db.session.commit()
    except Exception:
        db.session.rollback()


def _return_block_reason(sale):
    """Why this receipt cannot take a return now, or None if it can."""
    from .utils import local_date_of
    if (current_user.role == "cashier"
            and sale.cashier_id != current_user.id):
        return "You can only return goods on your own receipts."
    # Admin may return on any date; cashiers are limited to the same day.
    if (current_user.role != "admin"
            and local_date_of(sale.created_at) != date.today()):
        return ("Returns are allowed only on the SAME DAY as the sale. "
                "This receipt is from "
                f"{local_date_of(sale.created_at).strftime('%d %b %Y')}.")
    done = _returned_qty(sale)
    if all(done.get(it.id, 0) >= it.qty for it in sale.items):
        return "Everything on this receipt has already been returned."
    return None


@bp.route("/receipt/<int:sid>/return", methods=["GET", "POST"])
@login_required
@role_required("admin", "cashier")
def return_goods(sid):
    from .models import SaleReturn, ReturnItem
    from .utils import gen_return_no, add_with_unique_number
    sale = db.session.get(Sale, sid) or _abort()
    blocked = _return_block_reason(sale)
    if blocked:
        flash(blocked, "warning")
        return redirect(url_for("portal_pos.my_sales"))

    done = _returned_qty(sale)
    lines = [{"it": it, "returned": done.get(it.id, 0),
              "left": it.qty - done.get(it.id, 0)} for it in sale.items]
    default_method = sale.payment_method if sale.payment_method in (
        "CASH", "TRANSFER", "CARD", "POS") else "CASH"
    form = {"reason": "", "phone": "", "method": default_method}

    if request.method == "POST":
        form["reason"] = (request.form.get("reason") or "").strip()
        form["phone"]  = (request.form.get("customer_phone") or "").strip()
        form["method"] = (request.form.get("refund_method") or default_method).upper()
        errors = []
        if len(form["reason"]) < 3:
            errors.append("Type the reason for the return.")
        digits = "".join(ch for ch in form["phone"] if ch.isdigit())
        if len(digits) < 7:
            errors.append("Enter the customer's phone number.")
        if form["method"] not in ("CASH", "TRANSFER", "CARD", "POS"):
            errors.append("Choose how the money was given back.")

        picked = []
        for ln in lines:
            raw = (request.form.get(f"qty_{ln['it'].id}") or "").strip()
            if not raw:
                continue
            try:
                q = int(raw)
            except ValueError:
                errors.append(f"Quantity for {ln['it'].name} must be a whole number.")
                continue
            if q < 0:
                errors.append(f"Quantity for {ln['it'].name} cannot be negative.")
            elif q > ln["left"]:
                errors.append(f"{ln['it'].name}: only {ln['left']} can still be returned.")
            elif q > 0:
                picked.append((ln["it"], q))
        if not picked and not errors:
            errors.append("Enter how many of at least one item are coming back.")

        if errors:
            for e in errors:
                flash(e, "danger")
        else:
            ret = add_with_unique_number(
                lambda: SaleReturn(sale_id=sale.id,
                                   cashier_id=current_user.id, reason=form["reason"],
                                   customer_phone=form["phone"],
                                   refund_method=form["method"]),
                "return_no", gen_return_no)
            total = cost = 0.0
            for it, q in picked:
                sub = round(q * float(it.unit_price or 0), 2)
                c = q * float(it.cost_price or 0)
                total += sub
                cost += c
                db.session.add(ReturnItem(
                    return_id=ret.id, sale_item_id=it.id, name=it.name, qty=q,
                    unit_price=it.unit_price, cost_price=it.cost_price, subtotal=sub))
                # Put returned STOCK back on the shelf (services restock nothing).
                if it.item_type == "STOCK" and it.item_id:
                    s = db.session.get(Stock, it.item_id)
                    if s:
                        if it.kind == "PIECE":
                            s.piece_qty = (s.piece_qty or 0) + q
                        else:
                            s.bottle_qty = (s.bottle_qty or 0) + q
            ret.total = round(total, 2)
            ret.cost = round(cost, 2)
            db.session.commit()
            audit("RETURN", f"return={ret.return_no} receipt={sale.receipt_no} "
                            f"refund={total} method={form['method']}")
            _notify_admins_of_return(ret, sale, picked)
            flash(f"Return {ret.return_no} recorded. Refund {money(total)} "
                  f"given back by {form['method'].title()}.", "success")
            return redirect(url_for("portal_pos.my_sales"))

    return render_template("portal/pos/return_goods.html",
                           sale=sale, lines=lines, form=form,
                           any_left=any(ln["left"] > 0 for ln in lines))
