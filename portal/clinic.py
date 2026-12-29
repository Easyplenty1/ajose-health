"""Clinic blueprint — nurse and doctor workflow."""
from datetime import datetime
from flask import Blueprint, render_template, request, redirect, url_for, flash, abort, send_file, g, jsonify
from flask_login import login_required, current_user

from .models import db, Patient, Visit, Vital, Prescription, StaffUser
from .utils import role_required, audit, gen_patient_code

bp = Blueprint("portal_clinic", __name__)


# ── Offline idempotency ────────────────────────────────────────────────
# Forms captured on the phone while offline carry a one-time "_idem" token.
# When the phone later sends them, these hooks make sure a submission that was
# already saved on the PC is never saved a second time (safe double-send).
@bp.before_request
def _idem_check():
    if request.method == "POST":
        tok = (request.form.get("_idem") or "").strip()
        if tok:
            from .models import IdemKey
            try:
                if db.session.get(IdemKey, tok):
                    # already handled on a previous (maybe half-finished) send
                    if request.headers.get("X-Offline-Replay"):
                        return ("ALREADY_SAVED", 200)
                    flash("This entry was already saved.", "info")
                    return redirect(url_for("portal_main.index"))
            except Exception:
                db.session.rollback()
            g._idem_token = tok


@bp.after_request
def _idem_store(resp):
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


ALLOWED_REPORT_EXTS = {".pdf", ".jpg", ".jpeg", ".png", ".bmp",
                       ".tif", ".tiff", ".webp", ".gif"}


def _detect_report_ext(file_storage):
    """Work out the real file type, even when the file has no extension (some
    phones/downloads drop it). Trusts the content's magic bytes, then the name."""
    from pathlib import Path
    from werkzeug.utils import secure_filename
    name_ext = Path(secure_filename(file_storage.filename or "")).suffix.lower()
    if name_ext in ALLOWED_REPORT_EXTS:
        return name_ext
    try:
        head = file_storage.stream.read(16)
        file_storage.stream.seek(0)
    except Exception:
        return name_ext or None
    if head[:4] == b"%PDF":
        return ".pdf"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if head[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[:2] == b"BM":
        return ".bmp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if head[:2] in (b"II", b"MM"):
        return ".tif"
    return None


def _report_identity(data):
    """Identity read from a report, for the same-person guard."""
    if not data:
        return {"name": None, "sex": None, "age": None, "height": None}
    def _i(v):
        try: return int(str(v).strip())
        except Exception: return None
    return {
        "name": (data.get("patient_name") or "").strip() or None,
        "sex": (data.get("sex") or "").strip() or None,
        "age": _i(data.get("age")),
        "height": _i(data.get("height_cm")),
    }


def _report_sig(data):
    """Fingerprint a report by its testing time + measurement values, so the
    exact same report cannot be imported twice."""
    import hashlib
    if not data:
        return None
    parts = [str(data.get("tested_at") or "")]
    for m in (data.get("measurements") or []):
        parts.append(f"{m.get('name')}:{m.get('value')}")
    if len(parts) == 1 and not parts[0]:
        return None
    return hashlib.sha1("|".join(parts).encode("utf-8", "ignore")).hexdigest()


def _tested_dt(data):
    """Parse the report's Testing Time into a datetime, else None."""
    if not data or not data.get("tested_at"):
        return None
    s = str(data["tested_at"]).strip()
    for fmt in ("%Y/%m/%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except Exception:
            pass
    return None


def _norm_name(n):
    import re as _re
    return _re.sub(r"[^a-z0-9]", "", (n or "").lower())


def _identity_verdict(new_id, ref_id):
    """Decide if a new report belongs to the same person as ref_id.
    Returns (action, reason): action in 'ok' | 'ok_warn' | 'ok_noname' | 'block'."""
    if not ref_id:                       # first report sets the reference
        return ("ok", "")
    nn, rn = _norm_name(new_id.get("name")), _norm_name(ref_id.get("name"))
    def _xcheck():
        diffs = []
        for k, label in (("sex", "sex"), ("age", "age"), ("height", "height")):
            a, b = new_id.get(k), ref_id.get(k)
            if a is None or b is None:
                continue
            if k == "age":
                try:
                    if abs(int(a) - int(b)) <= 1:   # a birthday can change the age by 1
                        continue
                except Exception:
                    pass
            if a != b:
                diffs.append(f"{label} {a} vs {b}")
        return diffs
    if nn:                               # name was readable
        if rn and nn != rn:
            return ("block", f"this report is for {new_id.get('name')}, not {ref_id.get('name')}")
        diffs = _xcheck()
        if diffs:
            return ("ok_warn", "name matches but " + ", ".join(diffs) + " differ")
        return ("ok", "")
    # name not readable -> rely on sex/age/height
    have = [k for k in ("sex", "age", "height") if new_id.get(k) is not None]
    if not have:
        return ("block", "the name could not be read and no sex/age/height to verify")
    diffs = _xcheck()
    if diffs:
        return ("block", "the name could not be read and " + ", ".join(diffs) + " do not match")
    return ("ok_noname", "name could not be read, but sex/age/height match")


def _import_quantum_batch(file_list, patient, visit):
    """Import one or many Quantum files for a patient, enforcing the same-person
    guard. Returns (imported, warned, blocked) lists for the user. A
    different-person file is refused and its saved copy removed."""
    import json
    from pathlib import Path
    from flask import current_app
    from .models import TestRecord

    ref = None
    for t in (TestRecord.query.filter_by(patient_id=patient.id)
              .order_by(TestRecord.created_at.asc()).all()):
        if t.report_identity:
            try:
                rid = json.loads(t.report_identity)
            except Exception:
                rid = None
            if rid and (rid.get("name") or rid.get("sex") or rid.get("height")):
                ref = rid; break

    # signatures of reports already on this patient's file (to stop duplicates)
    existing_sigs = set(
        s for (s,) in db.session.query(TestRecord.report_sig)
        .filter(TestRecord.patient_id == patient.id,
                TestRecord.report_sig.isnot(None)).all())

    imported, warned, blocked = [], [], []
    batch_sigs = set()
    for fs in file_list:
        if not fs or not getattr(fs, "filename", ""):
            continue
        fname = fs.filename
        rec = _attach_quantum_file(fs, patient, visit)
        if rec == "NOT_PDF" or rec is None:
            blocked.append((fname, "it is not a valid PDF or image file"))
            continue

        def _drop(rec):
            try:
                p = Path(current_app.config["PORTAL_TESTS_DIR"]) / rec.pdf_filename
                db.session.expunge(rec)
                if p.exists():
                    p.unlink()
            except Exception:
                pass

        # duplicate report check (same testing time + values)
        if rec.report_sig and (rec.report_sig in existing_sigs or rec.report_sig in batch_sigs):
            label = rec.result_at.strftime("%d-%m-%y") if rec.result_at else (rec.pdf_original or fname)
            _drop(rec)
            blocked.append((rec.pdf_original or fname, f"this exact report ({label}) is already on file"))
            continue

        try:
            nid = json.loads(rec.report_identity or "{}")
        except Exception:
            nid = {}
        action, reason = _identity_verdict(nid, ref)
        if action == "block":
            _drop(rec)
            blocked.append((rec.pdf_original or fname, reason))
            continue
        if ref is None:
            ref = nid
        if rec.report_sig:
            batch_sigs.add(rec.report_sig)
        label = rec.result_at.strftime("%d-%m-%y") if rec.result_at else (rec.pdf_original or fname)
        if action in ("ok_warn", "ok_noname"):
            warned.append((rec.pdf_original or label, reason))
        imported.append(label)
    return imported, warned, blocked


def _flash_import_summary(imported, warned, blocked):
    if imported:
        flash("Imported and combined: " + ", ".join(imported) + ".", "success")
    for name, why in warned:
        flash(f"Added with a note, {name}: {why}. Please confirm it is correct.", "warning")
    for name, why in blocked:
        flash(f"Skipped {name}: {why}.", "danger")


def _doc_admin_recipients():
    """Active doctors and admins (except whoever is doing the sending)."""
    from .models import StaffUser
    try:
        return [u for u in StaffUser.query.filter(
                    StaffUser.role.in_(["admin", "doctor"]),
                    StaffUser.active == True).all()      # noqa: E712
                if u.id != getattr(current_user, "id", None)]
    except Exception:
        return []


def _notify_link(patient, headline, rec=None):
    """Send the doctor and admin a download link to what the nurse produced:
    a notice inside the app (Staff Chat) and, when email is set up, an email.
    The link opens the patient folder (report, slip, history) and, when there is
    an uploaded scan, a direct download of it. The links need a doctor/admin
    login, and work both online and on the local PC."""
    try:
        from flask import url_for
        from .models import Message
        folder = url_for("portal_clinic.patient_folder", pid=patient.id, _external=True)
        scan = None
        if rec is not None and getattr(rec, "id", None) and getattr(rec, "pdf_filename", None):
            scan = url_for("portal_clinic.test_file_download", rid=rec.id, _external=True)

        body = (f"🧬 {headline}: {patient.full_name} ({patient.patient_code}), "
                f"by {current_user.full_name}.\nOpen folder: {folder}")
        if scan:
            body += f"\nDownload scan: {scan}"

        recips = _doc_admin_recipients()
        for u in recips:
            db.session.add(Message(sender_id=current_user.id, recipient_id=u.id, body=body))

        # Email as well (best-effort: never block the clinic flow on mail).
        try:
            from .mailer import smtp_configured, send_email
            if smtp_configured():
                clinic = current_app.config.get("PORTAL_CLINIC_NAME", "AJOSE Herbal Care")
                subject = f"{clinic} — {headline}: {patient.full_name}"
                text = (f"{headline}: {patient.full_name} ({patient.patient_code}), "
                        f"by {current_user.full_name}.\n\n"
                        f"Open the patient folder (sign in as doctor or admin):\n{folder}\n")
                if scan:
                    text += f"\nDownload the uploaded scan:\n{scan}\n"
                html = (f"<p><b>{headline}:</b> {patient.full_name} "
                        f"({patient.patient_code}), by {current_user.full_name}.</p>"
                        f"<p><a href='{folder}'>Open the patient folder</a> "
                        f"(sign in as doctor or admin).</p>")
                if scan:
                    html += f"<p><a href='{scan}'>Download the uploaded scan</a></p>"
                for u in recips:
                    if (u.email or "").strip():
                        try:
                            send_email(u.email, subject, text, html)
                        except Exception:
                            pass
        except Exception:
            pass
    except Exception:
        pass


def _notify_admins_new_result(patient, label, rec=None):
    """A new test result was filed: tell the doctor and admin, with a link."""
    _notify_link(patient, f"New test result ({label})", rec=rec)


def _attach_quantum_file(file_storage, patient, visit=None):
    """Save an uploaded Quantum/report PDF, parse it if possible, and create a
    TestRecord attached to this patient (and visit). Returns the TestRecord or
    None if no usable file was given. Never raises: the file is kept even if
    reading fails, so the doctor always gets the report."""
    if not file_storage or not file_storage.filename:
        return None
    from pathlib import Path
    from werkzeug.utils import secure_filename
    from flask import current_app
    from .models import TestRecord
    from .pdf_extract import extract

    ext = _detect_report_ext(file_storage)
    if ext not in ALLOWED_REPORT_EXTS:
        return "NOT_PDF"

    tests_dir = Path(current_app.config["PORTAL_TESTS_DIR"])
    tests_dir.mkdir(parents=True, exist_ok=True)
    stored = f"quantum_{datetime.utcnow().strftime('%Y%m%d%H%M%S%f')}{ext}"
    file_storage.save(tests_dir / stored)

    data = None
    try:
        data = extract(str(tests_dir / stored))
    except Exception:
        data = None

    rec = TestRecord(
        patient_id=patient.id,
        visit_id=visit.id if visit else None,
        test_name=(data.get("kind") if data else None) or "Quantum Resonance Analysis",
        price=0.0, is_paid=True,
        nurse_id=current_user.id, nurse_name=current_user.full_name,
        uploaded_role=current_user.role,
        pdf_filename=stored, pdf_original=secure_filename(file_storage.filename),
        result_at=(_tested_dt(data) or datetime.utcnow()),
        extracted_summary=(data.get("summary") if data else None),
        abnormal_count=(data.get("abnormal") if data else None),
        measurements_json=(__import__("json").dumps(data.get("measurements"))
                           if data and data.get("measurements") else None),
        report_identity=__import__("json").dumps(_report_identity(data)),
        report_sig=_report_sig(data),
    )
    # Pre-parse the Hand-analysis rows now and cache them, so the across-visits
    # comparison opens instantly the first time it is viewed.
    try:
        from pathlib import Path as _Path
        _p = _Path(current_app.config["PORTAL_TESTS_DIR"]) / stored
        if stored and str(stored).lower().endswith(".pdf") and _p.exists():
            from pypdf import PdfReader as _Rdr
            from .hand_report import parse_hand_report as _php
            _rows = _php(_Rdr(str(_p)))
            if _rows:
                rec.hand_json = __import__("json").dumps(_rows)
    except Exception:
        pass
    db.session.add(rec)
    return rec


def _attach_quantum_stored(stored, original, patient, visit=None):
    """Attach a Quantum PDF that was already uploaded+saved (upload-first flow).
    Re-reads the stored file so the summary/abnormal count are authoritative."""
    from pathlib import Path
    from werkzeug.utils import secure_filename
    from flask import current_app
    from .models import TestRecord
    from .pdf_extract import extract
    if not stored or "/" in stored or "\\" in stored:
        return None
    path = Path(current_app.config["PORTAL_TESTS_DIR"]) / stored
    if not path.exists():
        return None
    data = None
    try:
        data = extract(str(path))
    except Exception:
        data = None
    rec = TestRecord(
        patient_id=patient.id,
        visit_id=visit.id if visit else None,
        test_name=(data.get("kind") if data else None) or "Quantum Resonance Analysis",
        price=0.0, is_paid=True,
        nurse_id=current_user.id, nurse_name=current_user.full_name,
        uploaded_role=current_user.role,
        pdf_filename=stored, pdf_original=secure_filename(original or "report.pdf"),
        result_at=(_tested_dt(data) or datetime.utcnow()),
        extracted_summary=(data.get("summary") if data else None),
        abnormal_count=(data.get("abnormal") if data else None),
        measurements_json=(__import__("json").dumps(data.get("measurements"))
                           if data and data.get("measurements") else None),
        report_identity=__import__("json").dumps(_report_identity(data)),
        report_sig=_report_sig(data),
    )
    # Pre-parse the Hand-analysis rows now and cache them, so the across-visits
    # comparison opens instantly the first time it is viewed.
    try:
        from pathlib import Path as _Path
        _p = _Path(current_app.config["PORTAL_TESTS_DIR"]) / stored
        if stored and str(stored).lower().endswith(".pdf") and _p.exists():
            from pypdf import PdfReader as _Rdr
            from .hand_report import parse_hand_report as _php
            _rows = _php(_Rdr(str(_p)))
            if _rows:
                rec.hand_json = __import__("json").dumps(_rows)
    except Exception:
        pass
    db.session.add(rec)
    return rec


# ════════════════════════════════ NURSE ════════════════════════════
@bp.route("/nurse")
@login_required
@role_required("nurse")
def nurse_queue():
    waiting = Visit.query.filter_by(status="WAITING_NURSE").order_by(Visit.id).all()
    return render_template("portal/clinic/nurse_queue.html", visits=waiting)


@bp.route("/nurse/patient-lookup")
@login_required
@role_required("nurse", "doctor", "admin")
def patient_lookup():
    """Live check for an existing patient of the same name (and sex), so the
    nurse is warned before registering the same person twice."""
    from flask import jsonify
    name = (request.args.get("name") or "").strip()
    sex = (request.args.get("sex") or "").upper().strip()
    if len(_norm_name(name)) < 3:
        return jsonify(matches=[])
    out = []
    for p in Patient.query.all():
        if _norm_name(p.full_name) == _norm_name(name):
            if sex and p.sex and p.sex.upper() != sex:
                continue
            out.append({"code": p.patient_code, "name": p.full_name,
                        "newcheck": url_for("portal_clinic.nurse_new_check", pid=p.id),
                        "folder": url_for("portal_clinic.patient_folder", pid=p.id)})
    return jsonify(matches=out)


def _link_tests_to_sale(visit_id, sale):
    """Capture the charge the nurse selected (the services for this visit, which
    include the test and any revisit amount) onto the visit's test record(s), so
    the Test Records page shows the price and payment and its total adds up by
    itself. No new Sale is created here, so the money is NOT counted twice in
    Earnings: the whole-check charge is put on the first test record of the
    visit and the record(s) are linked to the same sale."""
    if not visit_id or not sale:
        return
    from .models import TestRecord
    recs = (TestRecord.query.filter_by(visit_id=visit_id)
            .order_by(TestRecord.id.asc()).all())
    first = True
    for r in recs:
        r.sale_id = sale.id
        r.is_paid = True
        r.payment_method = sale.payment_method
        r.paid_at = sale.created_at
        r.price = float(sale.total or 0) if first else 0.0
        first = False


@bp.route("/nurse/register", methods=["GET", "POST"])
@login_required
@role_required("nurse")
def nurse_register():
    if request.method == "POST":
        # Payment is compulsory: the nurse must select at least one service
        # on the form. Validate before creating anything so no orphan visit.
        import json as _json
        try:
            _svc_sel = _json.loads(request.form.get("services_json") or "[]")
        except Exception:
            _svc_sel = []
        _svc_sel = [x for x in _svc_sel if isinstance(x, dict) and x.get("id")]
        if not _svc_sel:
            flash("Please add at least one service (the amount paid) before saving or sending.", "warning")
            return redirect(url_for("portal_clinic.nurse_register"))

        pid_raw = request.form.get("patient_id")
        if pid_raw:
            patient = db.session.get(Patient, int(pid_raw)) or abort(404)
        else:
            name = (request.form.get("full_name") or "").strip()
            if not name:
                flash("Enter patient name first.", "warning")
                return redirect(url_for("portal_clinic.nurse_register"))

            # Duplicate-patient guard: block a second registration of the same
            # person unless the nurse confirms it is a genuinely different person.
            if not request.form.get("confirm_new"):
                _sexv = (request.form.get("sex") or "").upper().strip()
                _dups = [o for o in Patient.query.all()
                         if _norm_name(o.full_name) == _norm_name(name)
                         and not (_sexv and o.sex and o.sex.upper() != _sexv)]
                if _dups:
                    names = ", ".join(f"{o.full_name} ({o.patient_code})" for o in _dups[:3])
                    flash(f"This patient already exists: {names}. For a returning patient use "
                          f"New Check. If this is truly a different person, tick 'register as a "
                          f"different person' and submit again.", "warning")
                    return redirect(url_for("portal_clinic.nurse_register"))

            def s(field):
                v = (request.form.get(field) or "").strip()
                return v or None

            # Numeric / date fields
            try:
                age_raw = (request.form.get("age") or "").strip()
                age = int(age_raw) if age_raw else None
            except ValueError:
                flash("Age must be a number.", "warning")
                return redirect(url_for("portal_clinic.nurse_register"))
            try:
                dob_raw = (request.form.get("date_of_birth") or "").strip()
                dob = datetime.strptime(dob_raw, "%Y-%m-%d").date() if dob_raw else None
            except ValueError:
                flash("Date of birth must be YYYY-MM-DD.", "warning")
                return redirect(url_for("portal_clinic.nurse_register"))

            patient = Patient(
                patient_code=gen_patient_code(),
                full_name=name,
                date_of_birth=dob,
                age=age,
                sex=(request.form.get("sex") or "").upper().strip() or None,
                marital_status=s("marital_status"),
                occupation=s("occupation"),
                religion=s("religion"),
                tribe=s("tribe"),
                state_of_origin=s("state_of_origin"),
                phone=s("phone"),
                address=s("address"),
                nok_name=s("nok_name"),
                nok_phone=s("nok_phone"),
                nok_relationship=s("nok_relationship"),
                blood_group=s("blood_group"),
                genotype=s("genotype"),
                allergies=s("allergies"),
                chronic_conditions=s("chronic_conditions"),
                current_medications=s("current_medications"),
                past_surgeries=s("past_surgeries"),
                family_history=s("family_history"),
                smokes=s("smokes"),
                drinks_alcohol=s("drinks_alcohol"),
                hmo_name=s("hmo_name"),
                hmo_number=s("hmo_number"),
                payment_plan=s("payment_plan"),
                created_by=current_user.id,
            )
            db.session.add(patient)
            db.session.flush()

        v = Visit(
            patient_id=patient.id,
            nurse_id=current_user.id,
            complaint=(request.form.get("complaint") or "").strip() or None,
            status="WAITING_NURSE",
            kind="register",
        )
        db.session.add(v)
        db.session.flush()

        # Import the Quantum report. Upload-first flow sends a 'quantum_stored'
        # filename (already uploaded + auto-read); otherwise fall back to a
        # plain file field. Either way it travels to the doctor with the patient.
        qmsg = ""
        qstored = (request.form.get("quantum_stored") or "").strip()
        if qstored:
            qres = _attach_quantum_stored(
                qstored, request.form.get("quantum_original"), patient, v)
        else:
            qres = _attach_quantum_file(request.files.get("quantum_pdf"), patient, v)
        if qres == "NOT_PDF":
            qmsg = " The report was not imported (use a PDF or an image file)."
        elif qres is not None:
            if qres.abnormal_count is not None:
                qmsg = (f" Quantum report attached and read "
                        f"({qres.abnormal_count} reading(s) outside normal range).")
            else:
                qmsg = " Report attached (could not auto-read it)."
            _lbl = qres.result_at.strftime("%d-%m-%y") if qres.result_at else "new"
            _notify_admins_new_result(patient, _lbl, rec=qres)

        # Record the service(s) selected at registration as this visit's
        # payment: creates a Sale (so it shows on the slip and in earnings).
        from .models import Service as _Svc, Sale as _Sale, SaleItem as _SaleItem
        from .utils import gen_receipt_no as _gen_rcpt
        _pay = (request.form.get("payment_method") or "CASH").strip() or "CASH"
        _total = 0.0
        _rows = []
        for _it in _svc_sel:
            _sv = db.session.get(_Svc, int(_it["id"]))
            if not _sv or not _sv.active:
                continue
            _q = int(_it.get("qty") or 1)
            _q = _q if _q > 0 else 1
            _sub = _q * float(_sv.price)
            _total += _sub
            _rows.append((_sv.id, _sv.name, _q, float(_sv.price), _sub))
        if _rows:
            _sale = _Sale(visit_id=v.id, cashier_id=current_user.id, total=_total,
                          payment_method=_pay, receipt_no=_gen_rcpt())
            db.session.add(_sale)
            db.session.flush()
            for _iid, _name, _q, _price, _sub in _rows:
                db.session.add(_SaleItem(
                    sale_id=_sale.id, item_type="SERVICE", item_id=_iid,
                    name=_name, qty=_q, unit_price=_price, cost_price=0.0, subtotal=_sub))
            v.cashier_id = current_user.id
            v.total_paid = (v.total_paid or 0) + _total
            # Show this charge as the test's price/payment on the Test Records page.
            _link_tests_to_sale(v.id, _sale)

        # Save (stay in nurse queue) or Send straight to the doctor.
        action = (request.form.get("action") or "save").strip()
        if action == "send":
            v.status = "WAITING_DOCTOR"
            v.sent_doctor_at = datetime.utcnow()

        db.session.commit()
        audit("VISIT_START",
              f"visit_id={v.id} patient_id={patient.id} action={action}")
        where = "sent to the doctor" if action == "send" else "started"
        flash(f"Visit #{v.id} {where} for {patient.full_name}.{qmsg}", "success")
        return redirect(url_for("portal_clinic.visit_slip", vid=v.id, saved="register"))

    from .models import Service as _Svc
    services = _Svc.query.filter_by(active=True).order_by(_Svc.name).all()
    return render_template("portal/clinic/nurse_register.html", services=services)


@bp.route("/nurse/quantum-extract", methods=["POST"])
@login_required
@role_required("nurse", "doctor")
def quantum_extract():
    """Upload-first: receive the Quantum PDF, save it, auto-read the basic
    details, and return them as JSON so the register form can fill itself in.
    The nurse then reviews and saves/sends the visit."""
    from pathlib import Path
    from werkzeug.utils import secure_filename
    from flask import current_app, jsonify
    from .pdf_extract import extract
    f = request.files.get("quantum_pdf")
    if not f or not f.filename:
        return jsonify(ok=False, error="No file received."), 400
    ext = _detect_report_ext(f)
    if ext not in ALLOWED_REPORT_EXTS:
        return jsonify(ok=False, error="Please use a PDF or an image (JPG, PNG)."), 400
    tests_dir = Path(current_app.config["PORTAL_TESTS_DIR"])
    tests_dir.mkdir(parents=True, exist_ok=True)
    stored = f"quantum_{datetime.utcnow().strftime('%Y%m%d%H%M%S%f')}{ext}"
    f.save(tests_dir / stored)
    data = None
    try:
        # Quick read for the live preview: full report (all pages) is read when
        # the visit is saved. For scans this keeps the nurse from waiting long.
        data = extract(str(tests_dir / stored), quick=True)
    except Exception:
        data = None
    sexmap = {"male": "M", "female": "F", "m": "M", "f": "F"}
    out = dict(ok=True, stored=stored, original=secure_filename(f.filename),
               parsed=bool(data), source=(data.get("source") if data else None))
    if data:
        out.update(
            name=data.get("patient_name") or "",
            sex=sexmap.get((data.get("sex") or "").strip().lower(), ""),
            age=data.get("age") or "",
            height_cm=data.get("height_cm") or "",
            weight_kg=data.get("weight_kg") or "")
        # A scanned preview only reads the first pages, so its counts are partial.
        # Show full counts only for text PDFs; scans get full counts after save.
        if data.get("source") != "ocr":
            out.update(abnormal=data.get("abnormal"), total=data.get("total"))
    return jsonify(out)


@bp.route("/view/test/<int:tid>")
@login_required
@role_required("nurse", "doctor", "admin")
def view_test_doc(tid):
    """In-app viewer for a saved report (PDF via built-in viewer, or image),
    so it always opens regardless of the browser's PDF settings."""
    from pathlib import Path
    from .models import TestRecord
    rec = db.session.get(TestRecord, tid) or abort(404)
    if not rec.pdf_filename:
        abort(404)
    ext = Path(rec.pdf_filename).suffix.lower()
    is_img = ext in (".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp", ".gif")
    return render_template("portal/clinic/doc_view.html", rec=rec, is_img=is_img,
                           file_url=url_for("portal_clinic.nurse_test_result", tid=tid))


@bp.route("/nurse/visit/<int:vid>/slip")
@login_required
@role_required("nurse", "doctor", "admin")
def visit_slip(vid):
    """Printable registration slip: patient information, the visit, any imported
    report, and the amount paid (taken from the Services Bill for this visit)."""
    from .models import Sale, SaleItem, TestRecord
    v = db.session.get(Visit, vid) or abort(404)
    sales = Sale.query.filter_by(visit_id=vid).order_by(Sale.id).all()
    items = []
    amount_paid = 0.0
    for s in sales:
        amount_paid += float(s.total or 0)
        for it in SaleItem.query.filter_by(sale_id=s.id).all():
            items.append(it)
    tests = (TestRecord.query.filter_by(visit_id=vid)
             .order_by(TestRecord.created_at.desc()).all())

    def _name(uid):
        u = db.session.get(StaffUser, uid) if uid else None
        return u.full_name if u else None

    return render_template("portal/clinic/visit_slip.html",
                           visit=v, patient=v.patient, items=items,
                           amount_paid=amount_paid, sales=sales, tests=tests,
                           nurse_name=_name(v.nurse_id), doctor_name=_name(v.doctor_id),
                           printed_at=datetime.now())


@bp.route("/nurse/visit/<int:vid>/vitals", methods=["GET", "POST"])
@login_required
@role_required("nurse")
def nurse_vitals(vid):
    v = db.session.get(Visit, vid) or abort(404)
    last = Vital.query.filter_by(visit_id=vid).order_by(Vital.id.desc()).first()
    if request.method == "POST":
        try:
            lmp = (request.form.get("lmp_date") or "").strip()
            lmp_date = datetime.strptime(lmp, "%Y-%m-%d").date() if lmp else None
            vit = Vital(
                visit_id=vid,
                temperature=_f(request.form.get("temperature")),
                blood_pressure=(request.form.get("blood_pressure") or "").strip() or None,
                pulse=_i(request.form.get("pulse")),
                respiratory_rate=_i(request.form.get("respiratory_rate")),
                spo2=_i(request.form.get("spo2")),
                blood_sugar=_f(request.form.get("blood_sugar")),
                weight=_f(request.form.get("weight")),
                height=_f(request.form.get("height")),
                pain_scale=_i(request.form.get("pain_scale")),
                triage_level=(request.form.get("triage_level") or "").strip() or None,
                arrival_mode=(request.form.get("arrival_mode") or "").strip() or None,
                lmp_date=lmp_date,
                pregnancy_status=(request.form.get("pregnancy_status") or "").strip() or None,
                notes=(request.form.get("notes") or "").strip() or None,
                nurse_id=current_user.id,
            )
        except ValueError:
            flash("One of the numeric or date fields is invalid.", "danger")
            return redirect(request.url)
        db.session.add(vit)
        db.session.commit()
        audit("VITALS_SAVE", f"visit_id={vid}")
        flash("Vitals saved.", "success")
        return redirect(url_for("portal_clinic.nurse_queue"))
    return render_template("portal/clinic/nurse_vitals.html", visit=v, vitals=last)


@bp.route("/nurse/visit/<int:vid>/send", methods=["POST"])
@login_required
@role_required("nurse")
def nurse_send(vid):
    v = db.session.get(Visit, vid) or abort(404)
    v.status = "WAITING_DOCTOR"
    v.sent_doctor_at = datetime.utcnow()
    if v.patient:
        _notify_link(v.patient, "Patient sent to doctor")
    db.session.commit()
    audit("VISIT_TO_DOCTOR", f"visit_id={vid}")
    flash("Sent to doctor.", "success")
    return redirect(url_for("portal_clinic.nurse_queue"))


@bp.route("/nurse/visit/<int:vid>/cancel", methods=["POST"])
@login_required
@role_required("nurse")
def nurse_cancel(vid):
    v = db.session.get(Visit, vid) or abort(404)
    v.status = "CANCELLED"
    db.session.commit()
    audit("VISIT_CANCEL", f"visit_id={vid}")
    flash("Visit cancelled.", "info")
    return redirect(url_for("portal_clinic.nurse_queue"))


# ────────── NURSE: Prescription queue ──────────
@bp.route("/nurse/rx-queue")
@login_required
@role_required("nurse")
def nurse_rx_queue():
    """Visits where the doctor (or admin) has written a prescription
    and is waiting for the nurse to administer it."""
    waiting = Visit.query.filter_by(status="WAITING_NURSE_RX").order_by(Visit.id).all()
    return render_template("portal/clinic/nurse_rx_queue.html", visits=waiting)


@bp.route("/nurse/visit/<int:vid>/rx")
@login_required
@role_required("nurse")
def nurse_view_rx(vid):
    v = db.session.get(Visit, vid) or abort(404)
    pres = Prescription.query.filter_by(visit_id=vid).order_by(Prescription.id.desc()).first()
    last_vital = Vital.query.filter_by(visit_id=vid).order_by(Vital.id.desc()).first()
    return render_template("portal/clinic/nurse_view_rx.html",
                           visit=v, prescription=pres, vitals=last_vital)


@bp.route("/nurse/visit/<int:vid>/mark-given", methods=["POST"])
@login_required
@role_required("nurse")
def nurse_mark_given(vid):
    v = db.session.get(Visit, vid) or abort(404)
    v.status = "COMPLETED"
    v.cashier_id = None  # no cashier involved
    v.total_paid = 0
    db.session.commit()
    audit("RX_MARKED_GIVEN", f"visit_id={vid}")
    flash("Medication marked as given. Visit completed.", "success")
    return redirect(url_for("portal_clinic.nurse_rx_queue"))


@bp.route("/nurse/visit/<int:vid>/forward-cashier", methods=["POST"])
@login_required
@role_required("nurse")
def nurse_forward_cashier(vid):
    v = db.session.get(Visit, vid) or abort(404)
    v.status = "WAITING_CASHIER"
    db.session.commit()
    audit("RX_FORWARDED_CASHIER", f"visit_id={vid}")
    flash("Sent to cashier for billing.", "success")
    return redirect(url_for("portal_clinic.nurse_rx_queue"))


# ════════════════════════════════ DOCTOR ═══════════════════════════
@bp.route("/doctor")
@login_required
@role_required("doctor")
def doctor_queue():
    waiting = Visit.query.filter_by(status="WAITING_DOCTOR").order_by(Visit.id).all()
    return render_template("portal/clinic/doctor_queue.html", visits=waiting)


@bp.route("/doctor/visit/<int:vid>", methods=["GET", "POST"])
@login_required
@role_required("doctor")
def doctor_consult(vid):
    v = db.session.get(Visit, vid) or abort(404)
    # Read tick: mark the result seen the first time the doctor opens it
    if request.method == "GET" and not v.doctor_seen_at:
        v.doctor_seen_at = datetime.utcnow()
        db.session.commit()
    last_vital = Vital.query.filter_by(visit_id=vid).order_by(Vital.id.desc()).first()
    pres = Prescription.query.filter_by(visit_id=vid).order_by(Prescription.id.desc()).first()

    if request.method == "POST":
        action = request.form.get("action") or "save"
        diag = (request.form.get("diagnosis") or "").strip()
        rx   = (request.form.get("prescription") or "").strip()
        if not diag and not rx:
            flash("Enter diagnosis or prescription first.", "warning")
            return redirect(request.url)
        # Replace previous
        Prescription.query.filter_by(visit_id=vid).delete()
        db.session.add(Prescription(
            visit_id=vid,
            diagnosis=diag, prescription=rx,
            doctor_id=current_user.id,
        ))
        v.doctor_id = current_user.id
        if action == "send":
            v.status = "WAITING_NURSE_RX"
        db.session.commit()
        audit("DIAGNOSIS_SAVE" if action != "send" else "VISIT_TO_NURSE_RX",
              f"visit_id={vid}")
        flash("Saved." if action != "send" else "Sent to nurse for medication.", "success")
        return redirect(url_for("portal_clinic.doctor_queue", saved="consult:%d" % vid))

    # Tests this patient has — so the doctor sees nurse-uploaded results,
    # the extracted details, and can open the original PDF right here.
    patient_tests = (TestRecord.query.filter_by(patient_id=v.patient_id)
                     .order_by(TestRecord.created_at.desc()).all())
    # Across-visit comparison shown first; the original file stays one click away
    _p, _docs, trend_cols, trend_rows = _build_patient_trend(v.patient_id)
    latest_doc = next((t for t in patient_tests if t.pdf_filename), None)
    return render_template("portal/clinic/doctor_consult.html",
                           visit=v, vitals=last_vital, prescription=pres,
                           patient_tests=patient_tests,
                           trend_cols=trend_cols, trend_rows=trend_rows,
                           latest_doc=latest_doc)


# ─── DOCTOR: Quick Rx (walk-in / lookup patient + write Rx → nurse) ───
@bp.route("/doctor/quick-rx", methods=["GET", "POST"])
@login_required
@role_required("doctor")
def doctor_quick_rx():
    """Pick a patient, write a prescription, send straight to the nurse Rx queue.
    Used when a patient walks straight to the doctor (no nurse vitals)."""
    if request.method == "POST":
        pid_raw = request.form.get("patient_id")
        if not pid_raw:
            flash("Pick a patient first.", "warning")
            return redirect(url_for("portal_clinic.doctor_quick_rx"))
        patient = db.session.get(Patient, int(pid_raw)) or abort(404)
        diag      = (request.form.get("diagnosis") or "").strip()
        rx        = (request.form.get("prescription") or "").strip()
        complaint = (request.form.get("complaint") or "").strip() or None
        if not diag and not rx:
            flash("Enter diagnosis or prescription first.", "warning")
            return redirect(url_for("portal_clinic.doctor_quick_rx"))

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
        audit("DOCTOR_QUICK_RX", f"visit_id={v.id} patient_id={patient.id}")
        flash(f"Prescription created for {patient.full_name} and sent to nurse.",
              "success")
        return redirect(url_for("portal_clinic.doctor_queue"))

    # GET — pick a patient
    q = (request.args.get("q") or "").strip()
    patients = []
    if q:
        like = f"%{q}%"
        patients = Patient.query.filter(db.or_(
            Patient.full_name.ilike(like),
            Patient.phone.ilike(like),
            Patient.patient_code.ilike(like),
        )).order_by(Patient.id.desc()).limit(50).all()
    pid = request.args.get("pid")
    selected = db.session.get(Patient, int(pid)) if pid and pid.isdigit() else None
    return render_template("portal/clinic/doctor_quick_rx.html",
                           q=q, patients=patients, selected=selected)


# ════════════════════════════════ NURSE: SERVICES BILL ═════════════
# Nurse takes payment for clinic services (Registration, Consultation,
# Wound dressing, Injection, etc.) and prints a receipt.

@bp.route("/nurse/services-bill")
@bp.route("/nurse/services-bill/visit/<int:vid>")
@login_required
@role_required("nurse")
def nurse_services_bill(vid=None):
    from .models import Visit, Patient
    visit = None
    patient_label = "Walk-in"
    if vid:
        visit = db.session.get(Visit, vid)
        if not visit:
            flash("Visit not found.", "danger")
            return redirect(url_for("portal_clinic.nurse_queue"))
        if visit.patient:
            patient_label = f"{visit.patient.full_name} ({visit.patient.patient_code})"
    return render_template("portal/clinic/nurse_services_bill.html",
                           visit=visit, patient_label=patient_label, vid=vid)


@bp.route("/nurse/services-checkout", methods=["POST"])
@login_required
@role_required("nurse")
def nurse_services_checkout():
    """Charge for services + create a Sale receipt that admin can re-print."""
    from flask import jsonify
    from .models import Service, Sale, SaleItem
    from .utils import gen_receipt_no
    data = request.get_json(silent=True) or {}
    items = data.get("items") or []
    payment = data.get("payment_method") or "CASH"
    visit_id = data.get("visit_id") or None

    if not items:
        return jsonify(ok=False, error="Cart is empty."), 400

    total = 0.0
    rows = []
    try:
        for it in items:
            qty = int(it["qty"])
            if qty <= 0:
                raise ValueError("qty must be positive")
            if it.get("type") != "SERVICE":
                return jsonify(ok=False,
                    error="Only SERVICE items can be billed here."), 400
            iid = int(it["id"])
            sv = db.session.get(Service, iid)
            if not sv or not sv.active:
                return jsonify(ok=False, error=f"Service {iid} not found."), 400
            price = float(sv.price)
            sub = qty * price
            total += sub
            rows.append((iid, sv.name, qty, price, sub))
    except (KeyError, ValueError, TypeError) as e:
        return jsonify(ok=False, error=f"Invalid cart: {e}"), 400

    receipt_no = gen_receipt_no()
    sale = Sale(visit_id=visit_id, cashier_id=current_user.id,
                total=total, payment_method=payment, receipt_no=receipt_no)
    db.session.add(sale)
    db.session.flush()
    for iid, name, qty, price, sub in rows:
        db.session.add(SaleItem(
            sale_id=sale.id, item_type="SERVICE", item_id=iid,
            name=name, qty=qty, unit_price=price,
            cost_price=0.0, subtotal=sub,
        ))
    if visit_id:
        v = db.session.get(Visit, visit_id)
        if v:
            v.cashier_id = current_user.id
            v.total_paid = (v.total_paid or 0) + total
    db.session.commit()
    audit("NURSE_SERVICE_SALE", f"receipt={receipt_no} total={total} visit={visit_id}")
    return jsonify(ok=True,
                   receipt_url=url_for("portal_clinic.nurse_receipt", sid=sale.id),
                   sale_id=sale.id)


@bp.route("/nurse/receipt/<int:sid>")
@login_required
@role_required("nurse", "admin")
def nurse_receipt(sid):
    from .models import Sale
    sale = db.session.get(Sale, sid) or abort(404)
    return render_template("portal/pos/receipt.html", sale=sale)


# ════════════════════════════════ HELPERS ══════════════════════════
def _f(x):
    if x is None or str(x).strip() == "":
        return None
    return float(x)


def _i(x):
    if x is None or str(x).strip() == "":
        return None
    return int(x)


# ════════════════════════════ LAB TESTS ════════════════════════════
# Nurse: order a test for a patient, record payment (creates a Sale so it
# shows in earnings), THEN upload the PDF result. No upload until paid.

from .models import TestRecord, Service, Sale, SaleItem
from .utils import gen_receipt_no

ALLOWED_TEST_EXT = {".pdf"}


@bp.route("/nurse/tests")
@role_required("nurse", "doctor")
@login_required
def nurse_tests():
    """List test orders: unpaid (need payment), paid (need result), and done."""
    show = request.args.get("show", "active")
    q = TestRecord.query
    if show == "unpaid":
        q = q.filter_by(is_paid=False)
    elif show == "awaiting":
        q = q.filter(TestRecord.is_paid.is_(True), TestRecord.pdf_filename.is_(None))
    elif show == "done":
        q = q.filter(TestRecord.pdf_filename.isnot(None))
    # 'active' = not yet done
    elif show == "active":
        q = q.filter(TestRecord.pdf_filename.is_(None))
    records = q.order_by(TestRecord.created_at.desc()).all()
    patients = Patient.query.order_by(Patient.full_name).all()
    # Only DIAGNOSTIC services belong in the tests dropdown (lab, imaging,
    # scans, etc.) — not consultation, massage or wound dressing. Anything
    # else the nurse still types in by hand.
    DIAG_CATS = ("Laboratory", "Imaging", "Radiology", "Scan", "Diagnostics", "Test")
    services = (Service.query.filter_by(active=True)
                .filter(Service.category.in_(DIAG_CATS))
                .order_by(Service.category, Service.name).all())
    # Fallback: if none are categorised yet, show all so nothing is hidden.
    if not services:
        services = Service.query.filter_by(active=True).order_by(Service.name).all()
    counts = {
        "unpaid": TestRecord.query.filter_by(is_paid=False).count(),
        "awaiting": TestRecord.query.filter(TestRecord.is_paid.is_(True),
                                            TestRecord.pdf_filename.is_(None)).count(),
    }
    return render_template("portal/clinic/nurse_tests.html",
                           records=records, patients=patients,
                           services=services, show=show, counts=counts)


@bp.route("/nurse/tests/order", methods=["POST"])
@role_required("nurse", "doctor")
@login_required
def nurse_test_order():
    """Create a test order for a patient (any of: a service, or typed name)."""
    patient_id = _i(request.form.get("patient_id"))
    if not patient_id or not db.session.get(Patient, patient_id):
        flash("Pick a valid patient.", "warning")
        return redirect(url_for("portal_clinic.nurse_tests"))

    # Test name + price can come from a chosen service OR a typed name+price.
    service_id = _i(request.form.get("service_id"))
    test_name = (request.form.get("test_name") or "").strip()
    price_raw = (request.form.get("price") or "").strip()

    if service_id:
        sv = db.session.get(Service, service_id)
        if not sv:
            flash("Service not found.", "warning")
            return redirect(url_for("portal_clinic.nurse_tests"))
        test_name = sv.name
        price = float(sv.price)
    else:
        if not test_name:
            flash("Choose a test from the list or type a test name.", "warning")
            return redirect(url_for("portal_clinic.nurse_tests"))
        try:
            price = float(price_raw or 0)
        except ValueError:
            price = 0.0

    rec = TestRecord(patient_id=patient_id, test_name=test_name, price=price,
                     nurse_id=current_user.id, nurse_name=current_user.full_name,
                     uploaded_role=current_user.role)
    db.session.add(rec)
    db.session.commit()
    audit("TEST_ORDER", f"patient={patient_id} test={test_name} price={price}")
    flash(f"Test '{test_name}' ordered. Record payment to unlock the result upload.",
          "success")
    return redirect(url_for("portal_clinic.nurse_tests"))


@bp.route("/nurse/tests/<int:tid>/pay", methods=["POST"])
@role_required("nurse", "doctor")
@login_required
def nurse_test_pay(tid):
    """Record the patient's payment for a test — creates a Sale (hits earnings)."""
    rec = db.session.get(TestRecord, tid) or abort(404)
    if rec.is_paid:
        flash("This test is already paid.", "info")
        return redirect(url_for("portal_clinic.nurse_tests"))
    method = (request.form.get("payment_method") or "CASH").upper()
    if method not in ("CASH", "TRANSFER"):
        method = "CASH"

    receipt_no = gen_receipt_no()
    sale = Sale(visit_id=rec.visit_id, cashier_id=current_user.id,
                total=rec.price, payment_method=method, receipt_no=receipt_no)
    if method == "CASH":
        sale.cash_paid = rec.price
    else:
        sale.transfer_paid = rec.price
    db.session.add(sale)
    db.session.flush()
    db.session.add(SaleItem(sale_id=sale.id, item_type="SERVICE", item_id=0,
                            name=f"Lab test: {rec.test_name}", qty=1,
                            unit_price=rec.price, cost_price=0.0, subtotal=rec.price))
    rec.is_paid = True
    rec.payment_method = method
    rec.sale_id = sale.id
    rec.paid_at = datetime.utcnow()
    db.session.commit()
    audit("TEST_PAID", f"test={tid} method={method} total={rec.price} receipt={receipt_no}")
    flash(f"Payment of ₦{rec.price:,.0f} recorded ({method}). You can now upload the result.",
          "success")
    return redirect(url_for("portal_clinic.nurse_tests"))


@bp.route("/nurse/tests/<int:tid>/upload", methods=["POST"])
@role_required("nurse", "doctor")
@login_required
def nurse_test_upload(tid):
    """Upload the PDF result — ONLY allowed once the test is paid."""
    from pathlib import Path
    from werkzeug.utils import secure_filename
    from flask import current_app
    rec = db.session.get(TestRecord, tid) or abort(404)

    # HARD GATE: no upload until paid.
    if not rec.is_paid:
        flash("This test has not been paid for yet. Record payment first.", "danger")
        return redirect(url_for("portal_clinic.nurse_tests"))

    f = request.files.get("result_pdf")
    if not f or not f.filename:
        flash("Choose a PDF file to upload.", "warning")
        return redirect(url_for("portal_clinic.nurse_tests"))
    ext = Path(secure_filename(f.filename)).suffix.lower()
    if ext not in ALLOWED_TEST_EXT:
        flash("Only PDF files are allowed for test results.", "danger")
        return redirect(url_for("portal_clinic.nurse_tests"))

    tests_dir = Path(current_app.config["PORTAL_TESTS_DIR"])
    tests_dir.mkdir(parents=True, exist_ok=True)
    stored = f"test_{rec.id}_{datetime.utcnow().strftime('%Y%m%d%H%M%S')}.pdf"
    f.save(tests_dir / stored)

    rec.pdf_filename = stored
    rec.pdf_original = secure_filename(f.filename)
    rec.result_at = datetime.utcnow()

    # Auto-extract readings if it's a recognised report (e.g. Quantum).
    # Never let extraction failure block the upload — the PDF is already saved.
    extracted_note = ""
    try:
        from .pdf_extract import extract
        data = extract(str(tests_dir / stored))
        if data:
            rec.extracted_summary = data.get("summary")
            rec.abnormal_count = data.get("abnormal")
            extracted_note = (f" Auto-read {data.get('total','?')} readings, "
                              f"{data.get('abnormal','?')} abnormal.")
    except Exception:
        pass

    # Tell the doctor and admin, with a download link to this result.
    try:
        if rec.patient:
            _notify_link(rec.patient, f"Test result uploaded ({rec.test_name})", rec=rec)
    except Exception:
        pass

    db.session.commit()
    audit("TEST_RESULT_UPLOAD", f"test={tid} file={stored} abnormal={rec.abnormal_count}")
    flash(f"Result uploaded for {rec.patient.full_name} — {rec.test_name}.{extracted_note}",
          "success")
    return redirect(url_for("portal_clinic.nurse_tests"))


@bp.route("/nurse/tests/<int:tid>/result.pdf")
@role_required("nurse", "doctor", "admin")
@login_required
def nurse_test_result(tid):
    """View/download a test's PDF — nurse, DOCTOR, or admin.
    The doctor must be able to open the original PDF a nurse uploaded."""
    from pathlib import Path
    from flask import current_app, send_from_directory
    rec = db.session.get(TestRecord, tid) or abort(404)
    if not rec.pdf_filename:
        abort(404)
    as_dl = request.args.get("dl") in ("1", "true", "yes")
    safe_name = "".join(c for c in f"{rec.patient.full_name}_{rec.test_name}"
                        if c.isalnum() or c in " _-").strip() or "report"
    file_ext = Path(rec.pdf_filename).suffix.lower() or ".pdf"
    return send_from_directory(current_app.config["PORTAL_TESTS_DIR"],
                               rec.pdf_filename, as_attachment=as_dl,
                               download_name=f"{safe_name}{file_ext}")


# ═══════════════════ PATIENT HISTORY / TIMELINE ════════════════════
# The "track the same person" view: one patient, every visit and test
# across time, who attended (nurse + doctor), with each PDF. Reachable by
# nurse, doctor and admin — so whoever sees the patient next has the full
# picture, including what a different nurse/doctor recorded before.

def _staff_name(uid):
    if not uid:
        return None
    u = db.session.get(StaffUser, uid)
    return u.full_name if u else None


@bp.route("/nurse/new-check/<int:pid>", methods=["GET", "POST"])
@role_required("nurse")
@login_required
def nurse_new_check(pid):
    """Returning patient: a quick new Quantum check. No re-registration, just the
    new report (required) + the service charge (required). Files into the folder."""
    patient = db.session.get(Patient, pid) or abort(404)
    if request.method == "POST":
        import json as _json
        try:
            _svc = _json.loads(request.form.get("services_json") or "[]")
        except Exception:
            _svc = []
        _svc = [x for x in _svc if isinstance(x, dict) and x.get("id")]
        qfiles = [f for f in request.files.getlist("quantum_pdf") if f and f.filename]
        if not qfiles:
            flash("Upload at least one Quantum result first.", "warning")
            return redirect(url_for("portal_clinic.nurse_new_check", pid=pid))
        if not _svc:
            flash("Add at least one service (the charge) before saving or sending.", "warning")
            return redirect(url_for("portal_clinic.nurse_new_check", pid=pid))

        v = Visit(patient_id=patient.id, nurse_id=current_user.id, status="WAITING_NURSE",
                  kind="recheck")
        db.session.add(v); db.session.flush()

        imported, warned, blocked = _import_quantum_batch(qfiles, patient, v)
        if not imported:
            db.session.rollback()
            _flash_import_summary(imported, warned, blocked)
            flash("No report could be added, so the check was not saved.", "danger")
            return redirect(url_for("portal_clinic.nurse_new_check", pid=pid))
        _flash_import_summary(imported, warned, blocked)
        _notify_admins_new_result(patient, imported[-1] if imported else "new")

        from .models import Service as _Svc, Sale as _Sale, SaleItem as _SaleItem
        from .utils import gen_receipt_no as _gen_rcpt
        _pay = (request.form.get("payment_method") or "CASH").strip() or "CASH"
        _total = 0.0; _rows = []
        for _it in _svc:
            _sv = db.session.get(_Svc, int(_it["id"]))
            if not _sv or not _sv.active:
                continue
            _q = int(_it.get("qty") or 1); _q = _q if _q > 0 else 1
            _sub = _q * float(_sv.price); _total += _sub
            _rows.append((_sv.id, _sv.name, _q, float(_sv.price), _sub))
        if _rows:
            _sale = _Sale(visit_id=v.id, cashier_id=current_user.id, total=_total,
                          payment_method=_pay, receipt_no=_gen_rcpt())
            db.session.add(_sale); db.session.flush()
            for _iid, _name, _q, _price, _sub in _rows:
                db.session.add(_SaleItem(sale_id=_sale.id, item_type="SERVICE", item_id=_iid,
                    name=_name, qty=_q, unit_price=_price, cost_price=0.0, subtotal=_sub))
            v.cashier_id = current_user.id
            v.total_paid = (v.total_paid or 0) + _total
            # Show this charge (test + revisit amount) as the test's price/payment.
            _link_tests_to_sale(v.id, _sale)

        action = (request.form.get("action") or "save").strip()
        if action == "send":
            v.status = "WAITING_DOCTOR"
            v.sent_doctor_at = datetime.utcnow()
        db.session.commit()
        audit("NEW_CHECK", f"visit={v.id} patient={pid} action={action}")
        flash(f"New check saved for {patient.full_name}.", "success")
        return redirect(url_for("portal_clinic.visit_slip", vid=v.id, saved="newcheck"))

    from .models import Service as _Svc
    services = _Svc.query.filter_by(active=True).order_by(_Svc.name).all()
    return render_template("portal/clinic/nurse_new_check.html",
                           patient=patient, services=services)


def _rx_ctx(patient):
    """Context for inline prescribing on the report: whether this user may
    prescribe (doctor/admin), and the list of drugs to choose from (active
    stock with bottle and piece prices)."""
    from .models import Stock
    can = getattr(current_user, "role", None) in ("doctor", "admin")
    stock = []
    if can:
        for s in Stock.query.filter_by(active=True).order_by(Stock.name).all():
            stock.append({"id": s.id, "name": s.name,
                          "bottle": float(s.unit_price or 0),
                          "piece": float(s.piece_price or 0),
                          "splittable": bool(s.splittable)})
    return {"can_prescribe": can, "rx_stock": stock, "rx_pid": patient.id}


@bp.route("/patient/<int:pid>/prescribe", methods=["POST"])
@role_required("doctor", "admin")
@login_required
def patient_prescribe(pid):
    """Doctor/admin: collate the drugs added on the report (by body system) into
    one prescription and send it to the cashier's pending list."""
    from flask import jsonify
    from .models import Patient, Visit, Prescription, PrescriptionItem, Stock
    patient = db.session.get(Patient, pid) or abort(404)
    data = request.get_json(silent=True) or {}
    items = data.get("items") or []
    diagnosis = (data.get("diagnosis") or "").strip()
    clean = []
    for it in items:
        try:
            sid = int(it.get("stock_id"))
            qty = int(it.get("qty") or 1)
        except (TypeError, ValueError):
            continue
        if qty <= 0:
            continue
        s = db.session.get(Stock, sid)
        if not s or not s.active:
            continue
        unit = "PIECE" if (it.get("unit") or "BOTTLE").upper() == "PIECE" else "BOTTLE"
        price = float(s.piece_price or 0) if unit == "PIECE" else float(s.unit_price or 0)
        clean.append(dict(stock_id=s.id, drug_name=s.name,
                          body_system=(it.get("body_system") or "")[:160],
                          unit=unit, qty=qty, unit_price=price,
                          dosage=(it.get("dosage") or "")[:160]))
    if not clean:
        return jsonify(ok=False, error="No valid drugs to prescribe."), 400
    v = Visit(patient_id=patient.id, nurse_id=current_user.id,
              status="WAITING_CASHIER", kind="prescript")
    db.session.add(v); db.session.flush()
    rx = Prescription(visit_id=v.id, diagnosis=diagnosis, doctor_id=current_user.id,
                      status="WAITING_CASHIER")
    db.session.add(rx); db.session.flush()
    for c in clean:
        db.session.add(PrescriptionItem(prescription_id=rx.id, **c))
    db.session.commit()
    audit("RX_SEND", f"patient={pid} rx={rx.id} items={len(clean)}")
    total = sum(c["qty"] * c["unit_price"] for c in clean)
    return jsonify(ok=True, rx_id=rx.id, count=len(clean), total=total)


def _build_patient_trend(pid):
    """Shared data for the folder and the A4 comparison: documents list plus the
    across-visit Actual Measurement Value table."""
    import json
    from .models import TestRecord
    patient = db.session.get(Patient, pid) or abort(404)
    tests = (TestRecord.query.filter_by(patient_id=pid)
             .order_by(TestRecord.created_at.asc()).all())

    # Backfill: reports uploaded before the comparison feature (or that failed
    # to read the first time) have no stored measurement values, so they would
    # be missing from the trend. Re-read their file once and fill them in, so the
    # comparison always reflects every report the nurse uploaded.
    _changed = False
    for t in tests:
        if not t.pdf_filename:
            continue
        # Re-read when values are missing, or when they predate the Testing
        # Result mark (older records have no 'result' field on each item).
        need = not t.measurements_json
        if not need and t.measurements_json:
            try:
                _m = json.loads(t.measurements_json)
                need = bool(_m) and "result" not in _m[0]
            except Exception:
                need = True
        if not need:
            continue
        try:
            from pathlib import Path
            from flask import current_app
            from .pdf_extract import extract
            p = Path(current_app.config["PORTAL_TESTS_DIR"]) / t.pdf_filename
            if not p.exists():
                continue
            info = extract(str(p)) or {}
            meas = info.get("measurements") or []
            if meas:
                t.measurements_json = json.dumps(meas)
                if not t.report_identity:
                    t.report_identity = json.dumps(_report_identity(info))
                if not t.report_sig:
                    t.report_sig = _report_sig(info)
                if t.result_at is None:
                    t.result_at = _tested_dt(info) or t.created_at
                _changed = True
        except Exception:
            pass
    if _changed:
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()

    docs = sorted(tests, key=lambda t: (t.result_at or t.created_at or datetime.min), reverse=True)

    trend_cols, item_order, seen = [], [], set()
    item_meta = {}   # key -> {category, name, range}
    tests_by_date = sorted(tests, key=lambda t: (t.result_at or t.created_at or datetime.min))
    for t in tests_by_date:
        meas = []
        if t.measurements_json:
            try:
                meas = json.loads(t.measurements_json)
            except Exception:
                meas = []
        if not meas:
            continue
        col = {"when": t.result_at or t.created_at, "cells": {}}
        for m in meas:
            key = (m.get("category", ""), m["name"])
            col["cells"][key] = {"value": m["value"], "flag": m.get("flag", "OK"),
                                 "result": m.get("result", "")}
            if key not in seen:
                seen.add(key); item_order.append(key)
                item_meta[key] = {"category": m.get("category", "") or "Other",
                                  "name": m["name"], "range": (m["low"], m["high"])}
        trend_cols.append(col)

    trend_rows = []
    for key in item_order:
        meta = item_meta[key]
        cells = []; prev = None
        for col in trend_cols:
            c = col["cells"].get(key)
            if c is None:
                cells.append({"v": None})
            else:
                v = c["value"]
                arrow = ""
                if prev is not None:
                    arrow = "up" if v > prev else ("down" if v < prev else "same")
                cells.append({"v": v, "flag": c["flag"], "result": c["result"], "arrow": arrow})
                prev = v
        trend_rows.append({"category": meta["category"], "name": meta["name"],
                           "range": meta["range"], "cells": cells})
    return patient, docs, trend_cols, trend_rows


def _group_trend(trend_rows):
    """Group flat trend rows by body system, preserving order, for a merged
    'Body System' column in the comparison tables."""
    groups = []
    idx = {}
    for r in trend_rows:
        c = r.get("category") or "Other"
        if c not in idx:
            idx[c] = len(groups)
            groups.append((c, []))
        groups[idx[c]][1].append(r)
    return groups


def _build_hand_trend(pid):
    """Across-visit comparison of the Hand analysis (sub-health trends) items:
    the machine's summary items, grouped by body system, one column per visit.
    Uses the summary section (same source as the single-visit Hand Report), so
    the two stay consistent."""
    from pathlib import Path
    from flask import current_app
    patient = db.session.get(Patient, pid) or abort(404)
    tests = (TestRecord.query.filter_by(patient_id=pid)
             .order_by(TestRecord.created_at.asc()).all())
    tests_by_date = sorted([t for t in tests if t.pdf_filename],
                           key=lambda t: (t.result_at or t.created_at or datetime.min))
    trend_cols, item_order, item_meta, seen = [], [], {}, set()
    import json as _json
    dirty = False
    for t in tests_by_date:
        rows = []
        # Use the cached parse if we already read this PDF once (fast path).
        if t.hand_json:
            try:
                rows = _json.loads(t.hand_json)
            except Exception:
                rows = []
        if not rows:
            p = Path(current_app.config["PORTAL_TESTS_DIR"]) / t.pdf_filename
            if p.exists() and str(p).lower().endswith(".pdf"):
                try:
                    from pypdf import PdfReader
                    from .hand_report import parse_hand_report
                    rows = parse_hand_report(PdfReader(str(p)))
                except Exception:
                    rows = []
            if rows:
                try:
                    t.hand_json = _json.dumps(rows)   # cache for next time
                    dirty = True
                except Exception:
                    pass
        if not rows:
            continue
        col = {"when": t.result_at or t.created_at, "cells": {}}
        for m in rows:
            key = (m.get("category", ""), m["name"])
            col["cells"][key] = {"value": m["value"], "flag": m.get("flag", "OK")}
            if key not in seen:
                seen.add(key); item_order.append(key)
                item_meta[key] = {"category": m.get("category", "") or "Other",
                                  "name": m["name"], "range": (m["low"], m["high"])}
        trend_cols.append(col)

    trend_rows = []
    for key in item_order:
        meta = item_meta[key]
        cells = []; prev = None
        for col in trend_cols:
            c = col["cells"].get(key)
            if c is None:
                cells.append({"v": None})
            else:
                v = c["value"]
                arrow = "" if prev is None else ("up" if v > prev else ("down" if v < prev else "same"))
                cells.append({"v": v, "flag": c["flag"], "result": "", "arrow": arrow})
                prev = v
        trend_rows.append({"category": meta["category"], "name": meta["name"],
                           "range": meta["range"], "cells": cells})
    if dirty:
        try:
            db.session.commit()   # save the newly cached parses
        except Exception:
            db.session.rollback()
    return patient, trend_cols, trend_rows


@bp.route("/prefetch.json")
@login_required
def prefetch_json():
    """List the pages the phone should pull down for offline use, so the PC's
    latest records come to the phone on Connect even if they were never opened.
    Returns recent patient folders plus the role landing page."""
    try:
        n = int(request.args.get("n", "30"))
    except Exception:
        n = 30
    n = max(1, min(n, 100))
    # most recently active patients first (by their latest visit)
    rows = (db.session.query(Visit.patient_id)
            .order_by(Visit.visit_date.desc()).limit(n * 4).all())
    seen, pids = set(), []
    for (pid,) in rows:
        if pid and pid not in seen:
            seen.add(pid); pids.append(pid)
        if len(pids) >= n:
            break
    urls = [url_for("portal_main.index")]
    for pid in pids:
        urls.append(url_for("portal_clinic.patient_folder", pid=pid))
    return jsonify(urls=urls, count=len(urls))


# ---------------------------------------------------------------------------
# Full clinic copy for offline devices.
# Each device keeps its own copy of the whole clinic (patients, visits, vitals,
# prescriptions, stock, services, sales, staff) so any staff can look up anyone
# with no network. The PC stays the master: on Connect the device pulls this
# snapshot and refreshes its local copy. Dataset per clinic is small, so a full
# snapshot is simplest and always consistent.
# ---------------------------------------------------------------------------
def _iso(dt):
    return dt.isoformat() if dt else None


def _row(obj, fields):
    out = {}
    for f in fields:
        v = getattr(obj, f, None)
        # dates and datetimes to ISO strings so JSON and IndexedDB keep them
        if hasattr(v, "isoformat"):
            v = v.isoformat()
        out[f] = v
    return out


def build_mirror():
    """Build the full clinic snapshot (dict) for an offline device's copy.
    Staff rows carry safe fields only (no password or PIN hashes). Shared by
    the session route below and the credentialed /sync/mirror endpoint."""
    from .models import Stock, Service, Sale, SaleItem, TestRecord

    patients = [_row(p, [
        "id", "patient_code", "full_name", "date_of_birth", "age", "sex",
        "marital_status", "occupation", "religion", "tribe", "state_of_origin",
        "phone", "address", "nok_name", "nok_phone", "nok_relationship",
        "blood_group", "genotype", "allergies", "chronic_conditions",
        "current_medications", "past_surgeries", "family_history", "smokes",
        "drinks_alcohol", "hmo_name", "hmo_number", "payment_plan",
        "created_at", "created_by",
    ]) for p in Patient.query.all()]

    visits = [_row(v, [
        "id", "patient_id", "visit_date", "status", "nurse_id", "doctor_id",
        "cashier_id", "complaint", "total_paid", "kind",
        "sent_doctor_at", "doctor_seen_at",
    ]) for v in Visit.query.all()]

    vitals = [_row(x, [
        "id", "visit_id", "temperature", "blood_pressure", "pulse",
        "respiratory_rate", "spo2", "blood_sugar", "weight", "height",
        "pain_scale", "triage_level", "arrival_mode", "lmp_date",
        "pregnancy_status", "notes", "taken_at", "nurse_id",
    ]) for x in Vital.query.all()]

    prescriptions = [_row(x, [
        "id", "visit_id", "diagnosis", "prescription", "doctor_id", "created_at",
    ]) for x in Prescription.query.all()]

    stock = [_row(s, [
        "id", "name", "category", "bottle_qty", "pcs_per_bottle", "piece_qty",
        "unit_price", "piece_price", "cost_price", "splittable",
        "reorder_level", "expiry_date", "active", "notes",
    ]) for s in Stock.query.all()]

    services = [_row(s, [
        "id", "name", "price", "category", "active",
    ]) for s in Service.query.all()]

    sales = [_row(s, [
        "id", "visit_id", "cashier_id", "total", "payment_method",
        "receipt_no", "created_at",
    ]) for s in Sale.query.all()]

    sale_items = [_row(s, [
        "id", "sale_id", "item_type", "item_id", "kind", "name",
        "qty", "unit_price", "subtotal",
    ]) for s in SaleItem.query.all()]

    staff = [_row(u, [
        "id", "username", "role", "full_name", "active",
    ]) for u in StaffUser.query.all()]

    # Lab / diagnostic records, so nurses and doctors also receive test results
    # offline. The raw file (pdf_blob) is left out to keep the copy light; the
    # summary and measurements travel so trends and results still show offline.
    test_records = [_row(t, [
        "id", "patient_id", "visit_id", "test_name", "price", "is_paid",
        "payment_method", "result_at", "nurse_id", "nurse_name", "uploaded_role",
        "extracted_summary", "abnormal_count", "measurements_json",
        "drive_file_id", "pdf_filename", "created_at",
    ]) for t in TestRecord.query.all()]

    import time as _t
    tables = dict(
        patients=patients, visits=visits, vitals=vitals,
        prescriptions=prescriptions, stock=stock, services=services,
        sales=sales, sale_items=sale_items, staff=staff,
        test_records=test_records,
    )
    return dict(
        ok=True,
        server_time=_iso(datetime.utcnow()),
        epoch=int(_t.time()),
        tables=tables,
        counts={k: len(v) for k, v in tables.items()},
    )


@bp.route("/mirror.json")
@login_required
def mirror_json():
    """Session route: the full clinic copy for a logged-in device."""
    return jsonify(build_mirror())


@bp.route("/testfile/<int:rid>")
@login_required
def test_file_download(rid):
    """Download a nurse-uploaded test file. Only the doctor, the admin, or the
    nurse who filed it may open it. Serves the file from the PC's disk when it
    is there (local), and from the database copy otherwise (online)."""
    from io import BytesIO
    from pathlib import Path
    from flask import current_app
    rec = db.session.get(TestRecord, rid) or abort(404)
    role = getattr(current_user, "role", None)
    if role not in ("admin", "doctor") and rec.nurse_id != getattr(current_user, "id", None):
        abort(403)
    dl_name = rec.pdf_original or rec.pdf_filename or "scan.pdf"
    # 1) The file on this PC's folder (local).
    if rec.pdf_filename:
        p = Path(current_app.config["PORTAL_TESTS_DIR"]) / rec.pdf_filename
        if p.exists():
            return send_file(str(p), as_attachment=True, download_name=dl_name)
    # 2) The copy in Google Drive (online), fetched behind this login.
    if getattr(rec, "drive_file_id", None):
        try:
            from .cloud import cloud_get_file
            got = cloud_get_file(rec.drive_file_id)
            if got:
                data, mime, name = got
                return send_file(BytesIO(data), as_attachment=True,
                                 download_name=(rec.pdf_original or name or dl_name),
                                 mimetype=mime or "application/octet-stream")
        except Exception:
            pass
    # 3) Last resort: a copy kept in the database (fallback).
    if rec.pdf_blob:
        return send_file(BytesIO(rec.pdf_blob), as_attachment=True, download_name=dl_name,
                         mimetype=rec.pdf_mime or "application/octet-stream")
    abort(404)


@bp.route("/patient/<int:pid>/folder")
@role_required("nurse", "doctor", "admin")
@login_required
def patient_folder(pid):
    """A per-patient folder: every report in one place, plus the across-visit
    Testing Result comparison."""
    patient, docs, trend_cols, trend_rows = _build_patient_trend(pid)
    groups = _group_trend(trend_rows)
    vids = {t.visit_id for t in docs if t.visit_id}
    visit_map = {v.id: v for v in Visit.query.filter(Visit.id.in_(vids)).all()} if vids else {}
    return render_template("portal/clinic/patient_folder.html",
                           patient=patient, docs=docs, visit_map=visit_map,
                           trend_cols=trend_cols, trend_rows=trend_rows, groups=groups)


# how many test columns portrait A4 can fit cleanly beside the 3 fixed columns
_PORTRAIT_MAX_TESTS = 3


def _slice_trend(trend_cols, trend_rows, keep):
    """Keep only the test columns at the given indices (most-recent subset) and
    recompute the ▲/▼ arrows across just those columns."""
    cols = [trend_cols[i] for i in keep]
    rows = []
    for r in trend_rows:
        prev = None
        cells = []
        for i in keep:
            c = r["cells"][i]
            if c.get("v") is None:
                cells.append({"v": None})
            else:
                v = c["v"]
                arrow = "" if prev is None else ("up" if v > prev else ("down" if v < prev else "same"))
                cells.append({"v": v, "flag": c.get("flag"), "result": c.get("result"), "arrow": arrow})
                prev = v
        if any(c.get("v") is not None for c in cells):
            rows.append({"category": r["category"], "name": r["name"],
                         "range": r["range"], "cells": cells})
    return cols, rows


@bp.route("/patient/<int:pid>/comparison")
@role_required("nurse", "doctor", "admin")
@login_required
def patient_comparison(pid):
    """A4 print view of the across-visit Testing Result comparison, with the logo
    watermark. Three fixed columns (Body System, Testing Item, Normal Range) then
    one column per test. Orientation is automatic by the number of tests, but the
    user can force portrait or landscape and pick how many recent tests to show;
    forcing portrait trims to the most recent tests that fit."""
    patient, docs, trend_cols, trend_rows = _build_patient_trend(pid)
    latest_doc = next((t for t in docs if t.pdf_filename), None)
    total = len(trend_cols)

    orient = (request.args.get("orient") or "auto").lower()
    nreq = (request.args.get("n") or "all").lower()

    limit = total
    if orient == "portrait":
        limit = min(limit, _PORTRAIT_MAX_TESTS)
    if nreq in ("2", "3", "4"):
        limit = min(limit, int(nreq))
    limit = max(1, min(limit, total)) if total else 0

    keep = list(range(total - limit, total)) if total else []
    cols2, rows2 = _slice_trend(trend_cols, trend_rows, keep) if keep else ([], [])
    shown = len(cols2)

    if orient == "portrait":
        orientation = "portrait"
    elif orient == "landscape":
        orientation = "landscape"
    else:
        orientation = "portrait" if shown <= _PORTRAIT_MAX_TESTS else "landscape"

    groups = _group_trend(rows2)
    fmt = (request.args.get("fmt") or "").lower()
    if fmt in ("pdf", "docx", "xlsx"):
        from .exports import comparison_export
        bio, mime, fname = comparison_export(fmt, patient, groups, cols2, _branding_dict(),
                                             orientation=orientation)
        return send_file(bio, mimetype=mime, as_attachment=True, download_name=fname)
    return render_template("portal/clinic/patient_comparison_a4.html",
                           patient=patient, trend_cols=cols2, groups=groups,
                           printed_at=datetime.now(), latest_doc=latest_doc,
                           orientation=orientation, orient=orient, nreq=nreq,
                           total_tests=total, shown=shown, trimmed=total - shown,
                           **_rx_ctx(patient))


@bp.route("/patient/<int:pid>/hand-comparison")
@role_required("nurse", "doctor", "admin")
@login_required
def patient_hand_comparison(pid):
    """Across-visit comparison limited to the Hand analysis (sub-health) items,
    grouped by body system, one column per visit. Same layout and controls as the
    main comparison, with its own title."""
    patient, trend_cols, trend_rows = _build_hand_trend(pid)
    total = len(trend_cols)
    orient = (request.args.get("orient") or "auto").lower()
    nreq = (request.args.get("n") or "all").lower()
    limit = total
    if orient == "portrait":
        limit = min(limit, _PORTRAIT_MAX_TESTS)
    if nreq in ("2", "3", "4"):
        limit = min(limit, int(nreq))
    limit = max(1, min(limit, total)) if total else 0
    keep = list(range(total - limit, total)) if total else []
    cols2, rows2 = _slice_trend(trend_cols, trend_rows, keep) if keep else ([], [])
    shown = len(cols2)
    if orient == "portrait":
        orientation = "portrait"
    elif orient == "landscape":
        orientation = "landscape"
    else:
        orientation = "portrait" if shown <= _PORTRAIT_MAX_TESTS else "landscape"
    groups = _group_trend(rows2)
    title = "HAND ANALYSIS, Actual Measurement Values across visits"
    fmt = (request.args.get("fmt") or "").lower()
    if fmt in ("pdf", "docx", "xlsx"):
        from .exports import comparison_export
        bio, mime, fname = comparison_export(fmt, patient, groups, cols2, _branding_dict(),
                                             orientation=orientation, title=title,
                                             fname_prefix="Hand_Comparison")
        return send_file(bio, mimetype=mime, as_attachment=True, download_name=fname)
    return render_template("portal/clinic/patient_comparison_a4.html",
                           patient=patient, trend_cols=cols2, groups=groups,
                           printed_at=datetime.now(), latest_doc=None,
                           orientation=orientation, orient=orient, nreq=nreq,
                           total_tests=total, shown=shown, trimmed=total - shown,
                           report_title=title, hand_mode=True, **_rx_ctx(patient))


def _branding_dict():
    """Clinic branding for file exports: name, currency and an absolute logo path."""
    import os
    from flask import current_app
    from .utils import get_setting
    logo_path = ""
    try:
        up = current_app.config.get("PORTAL_UPLOADS_DIR", "")
        fn = get_setting("logo_filename", "") or ""
        if fn and os.path.exists(os.path.join(up, fn)):
            logo_path = os.path.join(up, fn)
        else:
            cand = os.path.join(os.path.dirname(__file__), "static", "img", "ajose_logo.png")
            if os.path.exists(cand):
                logo_path = cand
    except Exception:
        logo_path = ""
    return {
        "name": get_setting("clinic_name", current_app.config.get("PORTAL_CLINIC_NAME", "AJOSE")),
        "tagline": get_setting("clinic_tagline", current_app.config.get("PORTAL_CLINIC_TAGLINE", "")),
        "address": get_setting("clinic_address", current_app.config.get("PORTAL_CLINIC_ADDRESS", "")),
        "phone": get_setting("clinic_phone", current_app.config.get("PORTAL_CLINIC_PHONE", "")),
        "currency": get_setting("currency_symbol", current_app.config.get("PORTAL_CURRENCY", "₦")) or "₦",
        "motto": get_setting("receipt_motto", "Trusted Herbal Care for Total Wellness"),
        "powered_by": get_setting("powered_by", "Easyplenty"),
        "logo_path": logo_path,
    }


def _accounts_data(anchor, period):
    """Aggregate nurse accounts for a day/week/month. Returns
    (table, totals, start, end, label). A nurse sees only their own figures."""
    from datetime import datetime as _dt, timedelta as _td
    from .models import StaffUser, TestRecord as _TR
    if period == "week":
        wk_start = anchor - _td(days=anchor.weekday())      # Monday
        start = _dt(wk_start.year, wk_start.month, wk_start.day)
        end = start + _td(days=7)
        label = "Week of " + wk_start.strftime("%d %b %Y")
    elif period == "month":
        start = _dt(anchor.year, anchor.month, 1)
        end = _dt(anchor.year + (anchor.month // 12), (anchor.month % 12) + 1, 1)
        label = anchor.strftime("%B %Y")
    else:
        period = "day"
        start = _dt(anchor.year, anchor.month, anchor.day)
        end = start + _td(days=1)
        label = anchor.strftime("%d %b %Y")

    vq = Visit.query.filter(Visit.visit_date >= start, Visit.visit_date < end)
    if current_user.role == "nurse":
        vq = vq.filter(Visit.nurse_id == current_user.id)
    visits = vq.all()

    rows = {}
    def _slot(nid):
        if nid not in rows:
            rows[nid] = {"reg_n": 0, "reg_amt": 0.0, "rec_n": 0, "rec_amt": 0.0, "tests": 0}
        return rows[nid]
    visit_ids_by_nurse = {}
    for v in visits:
        s = _slot(v.nurse_id)
        amt = v.total_paid or 0.0
        if (v.kind or "register") == "recheck":
            s["rec_n"] += 1; s["rec_amt"] += amt
        else:
            s["reg_n"] += 1; s["reg_amt"] += amt
        visit_ids_by_nurse.setdefault(v.nurse_id, set()).add(v.id)

    all_vids = [vid for s in visit_ids_by_nurse.values() for vid in s]
    if all_vids:
        for t in _TR.query.filter(_TR.visit_id.in_(all_vids)).all():
            for nid, vids in visit_ids_by_nurse.items():
                if t.visit_id in vids:
                    _slot(nid)["tests"] += 1
                    break

    names = {u.id: u.full_name for u in StaffUser.query.all()}
    table = []
    tot = {"reg_n": 0, "reg_amt": 0.0, "rec_n": 0, "rec_amt": 0.0, "tests": 0, "combined": 0.0}
    for nid, s in rows.items():
        combined = s["reg_amt"] + s["rec_amt"]
        table.append({"nurse": names.get(nid, "—"), **s, "combined": combined})
        for k in ("reg_n", "reg_amt", "rec_n", "rec_amt", "tests"):
            tot[k] += s[k]
        tot["combined"] += combined
    table.sort(key=lambda r: r["nurse"])
    return table, tot, start, end, label


@bp.route("/accounts")
@role_required("nurse", "admin")
@login_required
def nurse_accounts():
    """Nurse accounts for a day, week or month: new registrations and rechecks
    counted separately (count + amount), tests carried out, a total for each and a
    combined total. A nurse sees their own; admin sees every nurse. Exportable to
    PDF/Word/Excel and printable on the POS thermal printer."""
    from datetime import date as _date
    period = (request.args.get("period") or "day").lower()
    if period not in ("day", "week", "month"):
        period = "day"
    dstr = (request.args.get("date") or "").strip()
    try:
        anchor = _date.fromisoformat(dstr) if dstr else _date.today()
    except Exception:
        anchor = _date.today()
    fmt = (request.args.get("fmt") or "").lower()
    table, tot, start, end, label = _accounts_data(anchor, period)

    if fmt in ("pdf", "docx", "xlsx"):
        from .exports import accounts_export
        is_admin = (current_user.role == "admin")
        bio, mime, fname = accounts_export(fmt, table, tot, label, is_admin,
                                           _branding_dict())
        return send_file(bio, mimetype=mime, as_attachment=True, download_name=fname)
    if fmt == "thermal":
        return render_template("portal/clinic/nurse_accounts_thermal.html",
                               table=table, totals=tot, label=label, period=period,
                               printed_at=datetime.now())

    return render_template("portal/clinic/nurse_accounts.html",
                           table=table, totals=tot, day=anchor, period=period,
                           label=label, is_admin=(current_user.role == "admin"))


def _hand_report_rows(rec):
    """Parse the machine's Hand analysis Report (sub-health trends) out of a
    stored Quantum PDF and group it by body system. Returns (groups, info)."""
    from pathlib import Path
    from flask import current_app
    rows = []
    if rec and rec.pdf_filename and Path(rec.pdf_filename).suffix.lower() == ".pdf":
        p = Path(current_app.config["PORTAL_TESTS_DIR"]) / rec.pdf_filename
        if p.exists():
            try:
                from pypdf import PdfReader
                from .hand_report import parse_hand_report
                rows = parse_hand_report(PdfReader(str(p)))
            except Exception:
                rows = []
    groups = []
    idx = {}
    for r in rows:
        c = r.get("category") or "Other"
        if c not in idx:
            idx[c] = len(groups)
            groups.append((c, []))
        groups[idx[c]][1].append(r)
    return groups


@bp.route("/patient/<int:pid>/hand-report/<int:tid>")
@role_required("nurse", "doctor", "admin")
@login_required
def patient_hand_report(pid, tid):
    """A4 'Hand analysis Report' for a single test, in the clinic's layout:
    body system | Testing Item | Normal Range | Actual Measurement Value |
    Testing Result (blank) | System (blank). Shows only the machine's
    sub-health-trends items."""
    import json
    patient = db.session.get(Patient, pid) or abort(404)
    rec = db.session.get(TestRecord, tid) or abort(404)
    groups = _hand_report_rows(rec)
    ident = {}
    if rec.report_identity:
        try:
            ident = json.loads(rec.report_identity)
        except Exception:
            ident = {}
    info = {
        "name": ident.get("name") or patient.full_name,
        "sex": ident.get("sex") or patient.sex or "",
        "age": ident.get("age") or patient.age or "",
        "height": ident.get("height"),
        "tested_at": rec.result_at,
    }
    fmt = (request.args.get("fmt") or "").lower()
    if fmt in ("pdf", "docx", "xlsx"):
        from .exports import hand_report_export
        bio, mime, fname = hand_report_export(fmt, patient, groups, info, _branding_dict())
        return send_file(bio, mimetype=mime, as_attachment=True, download_name=fname)
    return render_template("portal/clinic/hand_report_a4.html",
                           patient=patient, rec=rec, groups=groups, info=info,
                           printed_at=datetime.now())


@bp.route("/patient/<int:pid>/last-slip")
@role_required("nurse", "doctor", "admin")
@login_required
def patient_last_slip(pid):
    """Open the patient's most recent visit slip (prints on the POS thermal)."""
    patient = db.session.get(Patient, pid) or abort(404)
    v = (Visit.query.filter_by(patient_id=pid)
         .order_by(Visit.id.desc()).first())
    if not v:
        flash("This patient has no visit yet, so there is no slip to print.", "warning")
        return redirect(url_for("portal_clinic.patient_folder", pid=pid))
    return redirect(url_for("portal_clinic.visit_slip", vid=v.id))


@bp.route("/test/<int:tid>/delete", methods=["POST"])
@role_required("nurse", "admin")
@login_required
def test_delete(tid):
    """Remove a report wrongly added to a folder (nurse/admin)."""
    from .models import TestRecord
    t = db.session.get(TestRecord, tid) or abort(404)
    pid = t.patient_id
    try:
        from pathlib import Path
        from flask import current_app
        if t.pdf_filename:
            p = Path(current_app.config["PORTAL_TESTS_DIR"]) / t.pdf_filename
            if p.exists():
                p.unlink()
    except Exception:
        pass
    db.session.delete(t); db.session.commit()
    audit("TEST_DELETE", f"test={tid} patient={pid}")
    flash("Report removed from the folder.", "success")
    return redirect(url_for("portal_clinic.patient_folder", pid=pid))


@bp.route("/patient/<int:pid>/history")
@role_required("nurse", "doctor", "admin")
@login_required
def patient_history(pid):
    from .models import Vital, Prescription, TestRecord
    patient = db.session.get(Patient, pid) or abort(404)

    visits = (Visit.query.filter_by(patient_id=pid)
              .order_by(Visit.visit_date.desc()).all())
    # build a unified, dated timeline
    timeline = []
    for v in visits:
        vitals = Vital.query.filter_by(visit_id=v.id).order_by(Vital.taken_at).all()
        rxs = Prescription.query.filter_by(visit_id=v.id).order_by(Prescription.created_at).all()
        timeline.append({
            "type": "visit",
            "when": v.visit_date,
            "visit": v,
            "nurse": _staff_name(v.nurse_id),
            "doctor": _staff_name(v.doctor_id),
            "complaint": v.complaint,
            "vitals": vitals,
            "rxs": rxs,
        })
    # tests (may or may not be tied to a visit) — always show, with PDF
    tests = (TestRecord.query.filter_by(patient_id=pid)
             .order_by(TestRecord.created_at.desc()).all())
    for t in tests:
        timeline.append({
            "type": "test",
            "when": t.result_at or t.paid_at or t.created_at,
            "test": t,
            "by": t.nurse_name,
        })
    # newest first
    timeline.sort(key=lambda x: x["when"] or datetime.min, reverse=True)

    return render_template("portal/clinic/patient_history.html",
                           patient=patient, timeline=timeline,
                           visit_count=len(visits), test_count=len(tests))


# ═══════════════════ QUANTUM UPLOAD-FIRST FLOW ═════════════════════
# The nurse's FIRST action: upload the Quantum PDF. The system extracts the
# patient details (name, age, sex, height, weight) and the readings, shows
# them, then the nurse confirms which patient it is (match existing or create
# a new one from the extracted details). The test record is created with the
# PDF already attached; payment is then recorded as usual.

@bp.route("/nurse/quantum-upload", methods=["GET", "POST"])
@role_required("nurse", "doctor")
@login_required
def quantum_upload():
    from pathlib import Path
    from werkzeug.utils import secure_filename
    from flask import current_app
    from .pdf_extract import extract

    if request.method == "GET":
        return render_template("portal/clinic/quantum_upload.html")

    f = request.files.get("quantum_pdf")
    if not f or not f.filename:
        flash("Choose the Quantum PDF to upload.", "warning")
        return redirect(url_for("portal_clinic.quantum_upload"))
    if Path(secure_filename(f.filename)).suffix.lower() != ".pdf":
        flash("The Quantum report must be a PDF file.", "danger")
        return redirect(url_for("portal_clinic.quantum_upload"))

    # Save the PDF straight away (so we never lose it), then extract.
    tests_dir = Path(current_app.config["PORTAL_TESTS_DIR"])
    tests_dir.mkdir(parents=True, exist_ok=True)
    stored = f"quantum_{datetime.utcnow().strftime('%Y%m%d%H%M%S%f')}.pdf"
    f.save(tests_dir / stored)

    data = None
    try:
        data = extract(str(tests_dir / stored))
    except Exception:
        data = None

    if not data:
        # Not a recognised Quantum report — keep the file, let the nurse
        # attach it to a patient manually via the normal tests screen.
        flash("Could not read this as a Quantum report, but the PDF was saved. "
              "You can attach it to a patient from the Lab Tests screen.", "warning")
        return redirect(url_for("portal_clinic.nurse_tests"))

    # Try to match an existing patient by the extracted name.
    extracted_name = (data.get("patient_name") or "").strip()
    suggested = None
    if extracted_name:
        suggested = Patient.query.filter(
            Patient.full_name.ilike(extracted_name)).first()
    patients = Patient.query.order_by(Patient.full_name).all()

    return render_template("portal/clinic/quantum_confirm.html",
                           data=data, stored=stored, original=secure_filename(f.filename),
                           suggested=suggested, patients=patients)


@bp.route("/nurse/quantum-confirm", methods=["POST"])
@role_required("nurse", "doctor")
@login_required
def quantum_confirm():
    from .models import TestRecord
    stored = (request.form.get("stored") or "").strip()
    original = (request.form.get("original") or "quantum.pdf").strip()
    if not stored or "/" in stored or "\\" in stored:
        flash("Upload session expired. Please upload again.", "warning")
        return redirect(url_for("portal_clinic.quantum_upload"))

    mode = request.form.get("patient_mode")  # 'existing' or 'new'
    if mode == "existing":
        pid = _i(request.form.get("patient_id"))
        patient = db.session.get(Patient, pid) if pid else None
        if not patient:
            flash("Pick the patient this report belongs to.", "warning")
            return redirect(url_for("portal_clinic.nurse_tests"))
    else:
        # create a new patient from the extracted details
        name = (request.form.get("new_name") or "").strip()
        if not name:
            flash("A name is required to create the patient.", "warning")
            return redirect(url_for("portal_clinic.nurse_tests"))
        patient = Patient(
            patient_code=gen_patient_code(),
            full_name=name,
            sex=(request.form.get("new_sex") or None),
            age=_i(request.form.get("new_age")),
            created_by=current_user.id,
        )
        # height/weight: store height in patient if the column exists; always
        # keep them in the record summary regardless.
        db.session.add(patient)
        db.session.flush()

    price_raw = (request.form.get("price") or "").strip()
    try:
        price = float(price_raw or 0)
    except ValueError:
        price = 0.0

    rec = TestRecord(
        patient_id=patient.id,
        test_name=request.form.get("test_name") or "Quantum Resonance Analysis",
        price=price,
        nurse_id=current_user.id, nurse_name=current_user.full_name,
        uploaded_role=current_user.role,
        pdf_filename=stored, pdf_original=original,
        result_at=datetime.utcnow(),
        extracted_summary=request.form.get("summary") or None,
        abnormal_count=_i(request.form.get("abnormal")),
    )
    db.session.add(rec)
    db.session.commit()
    audit("QUANTUM_UPLOAD", f"patient={patient.id} test={rec.id} abnormal={rec.abnormal_count}")
    flash(f"Quantum report saved for {patient.full_name}. "
          f"Now record the payment of ₦{price:,.0f} to complete it.", "success")
    return redirect(url_for("portal_clinic.nurse_tests"))


# ═══════════════════ PARK A CASE (nurse / doctor) ══════════════════
# Exactly like the cashier's parked cart: set aside a patient you're
# attending to serve someone else, then resume with one click. Each
# nurse/doctor sees only their own parked cases.

@bp.route("/park-case", methods=["POST"])
@role_required("nurse", "doctor")
@login_required
def park_case():
    from .models import ParkedCase
    patient_id = _i(request.form.get("patient_id"))
    visit_id = _i(request.form.get("visit_id"))
    note = (request.form.get("note") or "").strip()[:255]
    label = (request.form.get("label") or "").strip()
    if not label and patient_id:
        p = db.session.get(Patient, patient_id)
        label = p.full_name if p else "Patient"
    if not label:
        flash("Nothing to park.", "warning")
        return redirect(request.referrer or url_for("portal_clinic.nurse_queue"))
    pc = ParkedCase(staff_id=current_user.id, role=current_user.role,
                    patient_id=patient_id, visit_id=visit_id,
                    label=label, note=note)
    db.session.add(pc)
    db.session.commit()
    audit("PARK_CASE", f"patient={patient_id} label={label}")
    flash(f"Parked {label}. Resume any time from 📋 Parked.", "success")
    # return to the right home
    if current_user.role == "doctor":
        return redirect(url_for("portal_clinic.doctor_queue"))
    return redirect(url_for("portal_clinic.nurse_queue"))


@bp.route("/parked")
@role_required("nurse", "doctor")
@login_required
def parked_cases():
    from .models import ParkedCase
    rows = (ParkedCase.query.filter_by(staff_id=current_user.id)
            .order_by(ParkedCase.created_at.desc()).all())
    return render_template("portal/clinic/parked_cases.html", rows=rows)


@bp.route("/parked/<int:cid>/resume")
@role_required("nurse", "doctor")
@login_required
def parked_case_resume(cid):
    from .models import ParkedCase
    pc = db.session.get(ParkedCase, cid) or abort(404)
    if pc.staff_id != current_user.id:
        abort(403)
    pid = pc.patient_id
    vid = pc.visit_id
    db.session.delete(pc)   # resuming removes it from the parked list
    db.session.commit()
    audit("RESUME_CASE", f"case={cid} patient={pid}")
    # reopen where it makes sense: doctor -> consult if a visit, else history;
    # nurse -> vitals if a visit, else history
    if vid:
        v = db.session.get(Visit, vid)
        if v:
            if current_user.role == "doctor":
                return redirect(url_for("portal_clinic.doctor_consult", vid=vid))
            return redirect(url_for("portal_clinic.nurse_vitals", vid=vid))
    if pid:
        return redirect(url_for("portal_clinic.patient_history", pid=pid))
    return redirect(url_for("portal_clinic.nurse_queue"))


@bp.route("/parked/<int:cid>/delete", methods=["POST"])
@role_required("nurse", "doctor")
@login_required
def parked_case_delete(cid):
    from .models import ParkedCase
    pc = db.session.get(ParkedCase, cid) or abort(404)
    if pc.staff_id != current_user.id:
        abort(403)
    db.session.delete(pc)
    db.session.commit()
    audit("DISCARD_CASE", f"case={cid}")
    flash("Parked case discarded.", "info")
    return redirect(url_for("portal_clinic.parked_cases"))


def parked_count():
    """Badge count for the current user — used in the nav."""
    from .models import ParkedCase
    try:
        return ParkedCase.query.filter_by(staff_id=current_user.id).count()
    except Exception:
        return 0
