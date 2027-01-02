"""Sync receiver for the online backup copy.

The clinic PC pushes a small bundle here on a schedule: a fresh snapshot of
the database plus any report or upload files that changed. This instance
(running read only) swaps in the new data so it can show and print the latest
records from anywhere, including when the clinic PC is off.

Security: every push must carry the shared secret in the X-Sync-Secret header,
which matches AJOSE_SYNC_SECRET on this server. Without a configured secret the
endpoint refuses all pushes.
"""
import os
import io
import time
import zipfile
import tempfile
from flask import Blueprint, request, current_app, jsonify

from .models import db

bp = Blueprint("portal_sync", __name__)

_SQLITE_MAGIC = b"SQLite format 3\x00"


def _db_path():
    uri = current_app.config.get("SQLALCHEMY_DATABASE_URI", "")
    if uri.startswith("sqlite:///"):
        return uri[len("sqlite:///"):]
    return None


def _secret_ok(req):
    want = (current_app.config.get("PORTAL_SYNC_SECRET") or "").strip()
    if not want:
        return False  # not configured: refuse rather than accept anything
    got = (req.headers.get("X-Sync-Secret") or "").strip()
    # constant-time compare
    import hmac
    return hmac.compare_digest(want, got)


@bp.route("/push", methods=["POST"])
def push():
    if not _secret_ok(request):
        return jsonify(ok=False, error="unauthorized"), 401

    f = request.files.get("bundle")
    if not f:
        return jsonify(ok=False, error="no bundle"), 400

    raw = f.read()
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except Exception:
        return jsonify(ok=False, error="bad zip"), 400

    uploads_dir = current_app.config["PORTAL_UPLOADS_DIR"]
    tests_dir = current_app.config["PORTAL_TESTS_DIR"]
    dbp = _db_path()
    saved_files = 0
    db_replaced = False

    names = zf.namelist()
    # 1) files first (uploads + results)
    for name in names:
        if name.endswith("/"):
            continue
        low = name.replace("\\", "/")
        if low.startswith("portal_uploads/"):
            dest_dir, rel = uploads_dir, low[len("portal_uploads/"):]
        elif low.startswith("portal_test_results/"):
            dest_dir, rel = tests_dir, low[len("portal_test_results/"):]
        else:
            continue
        rel = os.path.basename(rel)  # flat, no path traversal
        if not rel:
            continue
        try:
            data = zf.read(name)
            os.makedirs(dest_dir, exist_ok=True)
            with open(os.path.join(dest_dir, rel), "wb") as out:
                out.write(data)
            saved_files += 1
        except Exception:
            pass

    # 2) database last, swapped in atomically
    if dbp and "ajose_portal.db" in names:
        data = zf.read("ajose_portal.db")
        if data[:16] == _SQLITE_MAGIC:
            try:
                os.makedirs(os.path.dirname(dbp), exist_ok=True)
                tmp = dbp + ".incoming"
                with open(tmp, "wb") as out:
                    out.write(data)
                db.session.remove()
                db.engine.dispose()
                os.replace(tmp, dbp)          # atomic on same filesystem
                db_replaced = True
            except Exception as e:
                return jsonify(ok=False, error="db swap failed: %s" % e), 500
        else:
            return jsonify(ok=False, error="not a sqlite db"), 400

    # remember when we last received
    try:
        stamp = os.path.join(os.path.dirname(dbp or uploads_dir), "last_sync.txt")
        with open(stamp, "w") as s:
            s.write(str(int(time.time())))
    except Exception:
        pass

    return jsonify(ok=True, files=saved_files, db=db_replaced), 200


@bp.route("/intake", methods=["POST"])
def intake():
    """Receive work captured by the bundled offline companion on a phone.

    The companion logs in with built-in accounts offline, saves work locally,
    and when it reaches the PC it posts here. We verify the real staff
    username and password, then create the records, each with a one-time token
    so nothing is saved twice."""
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    items = data.get("items") or []

    from .models import (StaffUser, IdemKey, Patient, Visit, Sale, SaleItem,
                         Vital, Prescription, Stock)
    from .utils import gen_patient_code, gen_receipt_no
    from sqlalchemy import func

    user = (StaffUser.query.filter(func.lower(StaffUser.username) == username.lower()).first()
            or StaffUser.query.filter_by(username=username).first())
    if not user or not user.check_password(password) or not getattr(user, "active", True):
        return jsonify(ok=False, error="login_rejected"), 401

    def _num(v):
        try:
            return float(v) if str(v).strip() != "" else None
        except Exception:
            return None

    def _resolve_visit(d):
        """Find the visit an offline vital/consult belongs to.
        By server visit_id, or the patient's latest open visit, or a visit
        created earlier this sync by a register token (patient_ref/visit_ref)."""
        vid = d.get("visit_id")
        if vid:
            v = db.session.get(Visit, int(vid))
            if v:
                return v
        ref = (d.get("visit_ref") or d.get("patient_ref") or "").strip()
        if ref:
            k = db.session.get(IdemKey, ref)
            if k and k.created_visit_id:
                v = db.session.get(Visit, k.created_visit_id)
                if v:
                    return v
        pid = d.get("patient_id")
        if pid:
            v = (Visit.query.filter_by(patient_id=int(pid))
                 .order_by(Visit.visit_date.desc()).first())
            if v:
                return v
            # no visit yet: make a recheck visit so the entry has a home
            v = Visit(patient_id=int(pid), status="WAITING_NURSE", kind="recheck",
                      nurse_id=user.id)
            db.session.add(v)
            db.session.flush()
            return v
        return None

    results = []
    for it in items:
        tok = (it.get("_idem") or "").strip()
        kind = it.get("kind")
        d = it.get("data") or {}
        try:
            if tok and db.session.get(IdemKey, tok):
                results.append({"id": tok, "status": "duplicate"})
                continue
            if kind == "patient":
                p = Patient(patient_code=gen_patient_code(),
                            full_name=(d.get("full_name") or "Unknown")[:120],
                            phone=(d.get("phone") or None),
                            sex=(d.get("sex") or None),
                            age=int(d["age"]) if str(d.get("age") or "").strip().isdigit() else None,
                            address=(d.get("address") or None),
                            blood_group=(d.get("blood_group") or None),
                            allergies=(d.get("allergy") or d.get("allergies") or None),
                            created_by=user.id)
                db.session.add(p)
                db.session.flush()
                v = Visit(patient_id=p.id, status="WAITING_NURSE", kind="register",
                          nurse_id=user.id, complaint=(d.get("complaint") or None))
                db.session.add(v)
                db.session.flush()
                if tok:
                    db.session.add(IdemKey(token=tok, route="/sync/intake",
                                           created_patient_id=p.id, created_visit_id=v.id))
                    db.session.commit()
                    results.append({"id": tok, "status": "ok",
                                    "patient_id": p.id, "visit_id": v.id})
                    continue
            elif kind == "vital":
                v = _resolve_visit(d)
                if not v:
                    results.append({"id": tok, "status": "skipped", "error": "no visit"})
                    continue
                db.session.add(Vital(
                    visit_id=v.id, nurse_id=user.id,
                    temperature=_num(d.get("temperature")),
                    blood_pressure=(d.get("blood_pressure") or None),
                    pulse=int(_num(d.get("pulse"))) if _num(d.get("pulse")) is not None else None,
                    spo2=int(_num(d.get("spo2"))) if _num(d.get("spo2")) is not None else None,
                    blood_sugar=_num(d.get("blood_sugar")),
                    weight=_num(d.get("weight")),
                    height=_num(d.get("height")),
                    notes=(d.get("notes") or None)))
            elif kind == "consult":
                v = _resolve_visit(d)
                if not v:
                    results.append({"id": tok, "status": "skipped", "error": "no visit"})
                    continue
                db.session.add(Prescription(
                    visit_id=v.id, doctor_id=user.id,
                    diagnosis=(d.get("diagnosis") or None),
                    prescription=(d.get("prescription") or None)))
                v.status = "WAITING_PHARMACY"
            elif kind == "sale":
                lines = d.get("lines") or []
                total = 0.0
                for l in lines:
                    total += float(l.get("qty") or 0) * float(l.get("price") or 0)
                pay = (d.get("payment") or "CASH").upper()
                sale = Sale(cashier_id=user.id, total=total, payment_method=pay,
                            receipt_no=gen_receipt_no(),
                            cash_paid=total if pay == "CASH" else 0.0,
                            transfer_paid=total if pay == "TRANSFER" else 0.0,
                            card_paid=total if pay == "CARD" else 0.0,
                            pos_paid=total if pay == "POS" else 0.0)
                db.session.add(sale)
                db.session.flush()
                for l in lines:
                    q = int(l.get("qty") or 1)
                    pr = float(l.get("price") or 0)
                    sid = l.get("stock_id")
                    st = Stock.query.get(int(sid)) if sid else None
                    if st:
                        # a real stock sale: link it and drop the quantity on the PC
                        db.session.add(SaleItem(sale_id=sale.id, item_type="STOCK", item_id=st.id,
                                                name=(l.get("name") or st.name)[:120], qty=q,
                                                unit_price=pr, cost_price=float(st.cost_price or 0),
                                                subtotal=q * pr))
                        st.bottle_qty = max(0, (st.bottle_qty or 0) - q)
                        try: st.updated_at = __import__("datetime").datetime.utcnow()
                        except Exception: pass
                    else:
                        db.session.add(SaleItem(sale_id=sale.id, item_type="OFFLINE", item_id=None,
                                                name=(l.get("name") or "item")[:120], qty=q,
                                                unit_price=pr, cost_price=0.0, subtotal=q * pr))

            elif kind == "stock":
                # add or edit a product from a phone
                sid = d.get("id")
                st = Stock.query.get(int(sid)) if sid else None
                if st is None:
                    st = Stock(name=(d.get("name") or "Item")[:120])
                    db.session.add(st)
                for fld in ("name", "category", "notes"):
                    if d.get(fld) is not None:
                        setattr(st, fld, d.get(fld))
                for fld in ("bottle_qty", "piece_qty", "pcs_per_bottle", "reorder_level"):
                    if d.get(fld) is not None:
                        setattr(st, fld, int(float(d.get(fld) or 0)))
                for fld in ("unit_price", "piece_price", "cost_price"):
                    if d.get(fld) is not None:
                        setattr(st, fld, float(d.get(fld) or 0))
                if d.get("active") is not None:
                    st.active = bool(d.get("active"))
                try: st.updated_at = __import__("datetime").datetime.utcnow()
                except Exception: pass

            elif kind == "user":
                # add or edit a staff login from a phone
                uid_ = d.get("id")
                su = StaffUser.query.get(int(uid_)) if uid_ else None
                if su is None and d.get("username"):
                    su = StaffUser.query.filter(func.lower(StaffUser.username) == str(d.get("username")).lower()).first()
                if su is None:
                    su = StaffUser(username=(d.get("username") or "user"),
                                   full_name=(d.get("full_name") or ""),
                                   role=(d.get("role") or "nurse"),
                                   password=(d.get("password") or ""))
                    db.session.add(su)
                else:
                    if d.get("username"):  su.username  = d.get("username")
                    if d.get("full_name"): su.full_name = d.get("full_name")
                    if d.get("role"):      su.role      = d.get("role")
                # password arrives already hashed (werkzeug scrypt); store as-is
                if d.get("password"):
                    su.password = d.get("password")
                if d.get("active") is not None:
                    su.active = bool(d.get("active"))
                try: su.updated_at = __import__("datetime").datetime.utcnow()
                except Exception: pass
            else:
                results.append({"id": tok, "status": "skipped"})
                continue
            if tok:
                db.session.add(IdemKey(token=tok, route="/sync/intake"))
            db.session.commit()
            results.append({"id": tok, "status": "ok"})
        except Exception as e:
            db.session.rollback()
            results.append({"id": tok, "status": "error", "error": str(e)[:120]})

    return jsonify(ok=True, user=user.username, results=results)


@bp.route("/mirror", methods=["POST"])
def mirror():
    """Credentialed full clinic copy for the bundled offline app on a phone.

    The bundled app has no server session, so it logs in here with the real
    staff username and password, and on success receives the whole clinic
    snapshot to keep on the device for offline lookups. The PC stays master."""
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""

    from .models import StaffUser
    from sqlalchemy import func

    user = (StaffUser.query.filter(func.lower(StaffUser.username) == username.lower()).first()
            or StaffUser.query.filter_by(username=username).first())
    if not user or not user.check_password(password) or not getattr(user, "active", True):
        return jsonify(ok=False, error="login_rejected"), 401

    from .clinic import build_mirror
    snap = build_mirror()
    snap["user"] = {"username": user.username, "role": user.role,
                    "full_name": user.full_name}
    return jsonify(snap)


@bp.route("/status")
def status():
    """Lightweight check that the online copy is alive and when it last synced."""
    dbp = _db_path()
    last = 0
    try:
        stamp = os.path.join(os.path.dirname(dbp or current_app.config["PORTAL_UPLOADS_DIR"]), "last_sync.txt")
        if os.path.exists(stamp):
            last = int(open(stamp).read().strip() or "0")
    except Exception:
        last = 0
    return jsonify(ok=True,
                   read_only=bool(current_app.config.get("PORTAL_READONLY")),
                   last_sync=last), 200


def _lan_denied(body):
    """Return (json, code) if this local-network call must be refused, else None.
    Local network only: never on the internet-facing online clinic, only from a
    private address, and only with the shared secret, so clinic data is not
    exposed on the internet."""
    from .cloud import get_cloud_config
    uri = str(current_app.config.get("SQLALCHEMY_DATABASE_URI", ""))
    if uri.startswith("postgresql"):
        return jsonify(ok=False, error="not available online"), 403
    ra = (request.remote_addr or "")
    private = (ra.startswith("10.") or ra.startswith("192.168.") or ra.startswith("127.")
               or ra in ("", "::1") or ra.startswith("::ffff:10.")
               or ra.startswith("::ffff:192.168.") or ra.startswith("::ffff:127.")
               or any(ra.startswith("172.%d." % n) for n in range(16, 32))
               or any(ra.startswith("::ffff:172.%d." % n) for n in range(16, 32)))
    if not private:
        return jsonify(ok=False, error="local network only"), 403
    want = str(get_cloud_config().get("secret") or "")
    if want and str((body or {}).get("secret") or "") != want:
        return jsonify(ok=False, error="bad secret"), 403
    return None


@bp.route("/lan-pull", methods=["POST"])
def lan_pull():
    """Hand this PC's full copy to another AJOSE computer on the same local
    network (they merge it, newest wins)."""
    from .cloud import build_tables
    body = request.get_json(silent=True) or {}
    denied = _lan_denied(body)
    if denied:
        return denied
    return jsonify(ok=True, tables=build_tables()), 200


@bp.route("/lan-sync", methods=["POST"])
def lan_sync():
    """Hub endpoint: another PC sends its copy, the hub merges it (newest wins,
    nothing deleted) and hands back the merged copy, so one round trip keeps both
    in step. This is what lets many PCs scale through a single local hub."""
    from .cloud import build_tables, apply_tables
    body = request.get_json(silent=True) or {}
    denied = _lan_denied(body)
    if denied:
        return denied
    try:
        apply_tables(body.get("tables") or {})
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 500
    return jsonify(ok=True, tables=build_tables()), 200


@bp.route("/lan-peers")
def lan_peers():
    """The AJOSE computers this one can currently see on the local network."""
    try:
        from .lan import PEERS, PEER_FRESH
        now = __import__("time").time()
        peers = [{"name": p.get("name", ""), "url": p.get("url", "")}
                 for p in PEERS.values() if now - p.get("ts", 0) < PEER_FRESH]
    except Exception:
        peers = []
    return jsonify(ok=True, peers=peers), 200
