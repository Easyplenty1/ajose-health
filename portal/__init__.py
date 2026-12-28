"""Ajose health App — drop-in Flask package. register_portal(app, db, login_manager)."""
import os
from datetime import timedelta
from flask import Blueprint, redirect, url_for, render_template, send_from_directory
from flask_login import current_user
from . import extensions

__all__ = ["register_portal", "load_portal_user", "STAFF_PREFIX"]
STAFF_PREFIX = "staff:"
_HOMES = {"admin":"portal_admin.dashboard","cashier":"portal_pos.dashboard",
          "doctor":"portal_clinic.doctor_queue","nurse":"portal_clinic.nurse_queue"}

def _home_for(user):
    return redirect(url_for(_HOMES.get(getattr(user,"role",None),"portal_auth.login")))

def _is_staff(user):
    from .models import StaffUser
    return isinstance(user, StaffUser)

def load_portal_user(uid):
    if not isinstance(uid,str) or not uid.startswith(STAFF_PREFIX):
        return None
    from .models import StaffUser
    try:
        return extensions.db.session.get(StaffUser, int(uid[len(STAFF_PREFIX):]))
    except (ValueError, TypeError):
        return None

_TEST_BLOB_HOOK = {"done": False}


def _install_test_blob_capture(db):
    """Make sure every uploaded test file is stored where its download link can
    reach it, whichever upload path created it.

      - On the PC (local): the file is already saved in the Documents folder on
        disk, so nothing is stored in the database.
      - Online (cloud database): the file is uploaded to Google Drive through the
        cloud script and only its Drive id is kept, so the database holds records
        only. If Drive is not set up or the upload fails, the bytes are kept in
        the database as a fallback so the scan is never lost.

    Registered once."""
    if db is None or _TEST_BLOB_HOOK["done"]:
        return
    from sqlalchemy import event

    @event.listens_for(db.session, "before_flush")
    def _offload_test_file(session, flush_ctx, instances):
        import os
        from flask import current_app
        from .models import TestRecord
        try:
            tests_dir = current_app.config.get("PORTAL_TESTS_DIR")
            uri = str(current_app.config.get("SQLALCHEMY_DATABASE_URI", ""))
        except Exception:
            return
        if not tests_dir:
            return
        online = uri.startswith("postgresql")
        if not online:
            return   # local: the file lives in the Documents folder on disk
        for obj in list(session.new) + list(session.dirty):
            if not isinstance(obj, TestRecord):
                continue
            if not obj.pdf_filename or obj.drive_file_id or obj.pdf_blob:
                continue
            try:
                p = os.path.join(tests_dir, obj.pdf_filename)
                if not (os.path.exists(p) and os.path.getsize(p) > 0):
                    continue
                with open(p, "rb") as fh:
                    raw = fh.read()
                n = obj.pdf_filename.lower()
                mime = ("application/pdf" if n.endswith(".pdf")
                        else "image/jpeg" if n.endswith((".jpg", ".jpeg"))
                        else "image/png" if n.endswith(".png")
                        else "image/bmp" if n.endswith(".bmp")
                        else "application/octet-stream")
                fid = None
                try:
                    from .cloud import cloud_save_file, cloud_configured
                    if cloud_configured():
                        fid = cloud_save_file(obj.pdf_original or obj.pdf_filename, mime, raw,
                                              folder="AJOSE Scans")
                except Exception:
                    fid = None
                if fid:
                    obj.drive_file_id = fid          # in Drive; Neon keeps records only
                else:
                    obj.pdf_blob = raw               # fallback so the scan is not lost
                    obj.pdf_mime = mime
            except Exception:
                pass

    _TEST_BLOB_HOOK["done"] = True


def register_portal(app, db=None, login_manager=None, url_prefix="/portal",
                    uploads_dir=None, voice_dir=None):
    extensions.bind(db, login_manager)
    _install_test_blob_capture(db)
    inst = app.instance_path
    app.config.setdefault("PORTAL_UPLOADS_DIR", uploads_dir or os.path.join(inst,"portal_uploads"))
    app.config.setdefault("PORTAL_VOICE_DIR", voice_dir or os.path.join(inst,"portal_voice"))
    app.config.setdefault("PORTAL_TESTS_DIR", os.environ.get("PORTAL_TESTS_DIR")
                          or os.path.join(inst, "portal_test_results"))
    os.makedirs(app.config["PORTAL_TESTS_DIR"], exist_ok=True)
    app.config.setdefault("PORTAL_APP_NAME","Ajose health App")
    app.config.setdefault("PORTAL_CLINIC_NAME","AJOSE Herbal Care")
    app.config.setdefault("PORTAL_CLINIC_TAGLINE","Trusted Herbal Care for Total Wellness")
    app.config.setdefault("PORTAL_CLINIC_ADDRESS","")
    app.config.setdefault("PORTAL_CLINIC_PHONE","")
    app.config.setdefault("PORTAL_CURRENCY","₦")
    app.config.setdefault("PORTAL_LOGIN_MAX_TRIES",6)
    app.config.setdefault("PORTAL_LOGIN_WINDOW_MIN",15)
    app.config.setdefault("PORTAL_SESSION_HOURS",8)
    # Online backup copy: when AJOSE_READONLY is set, this instance shows records
    # for viewing and printing only and refuses any change. The clinic PC pushes
    # its data here with the shared secret AJOSE_SYNC_SECRET.
    app.config.setdefault("PORTAL_READONLY",
        str(os.environ.get("AJOSE_READONLY","")).lower() in ("1","true","yes","on"))
    app.config.setdefault("PORTAL_SYNC_SECRET", os.environ.get("AJOSE_SYNC_SECRET",""))
    # ── Email (password reset). Pre-wired for Gmail so the admin only needs to
    # enter their sending address and a Gmail App Password in Settings → Email.
    # Any value entered in Settings still overrides these. No secret in code. ──
    app.config.setdefault("PORTAL_SMTP_HOST",     os.environ.get("PORTAL_SMTP_HOST", "smtp.gmail.com"))
    app.config.setdefault("PORTAL_SMTP_PORT",     os.environ.get("PORTAL_SMTP_PORT", "587"))
    app.config.setdefault("PORTAL_SMTP_USER",     os.environ.get("PORTAL_SMTP_USER", ""))
    app.config.setdefault("PORTAL_SMTP_PASSWORD", os.environ.get("PORTAL_SMTP_PASSWORD", ""))
    app.config.setdefault("PORTAL_SMTP_SSL",      os.environ.get("PORTAL_SMTP_SSL", "0"))
    app.config.setdefault("PORTAL_MAIL_FROM",     os.environ.get("PORTAL_MAIL_FROM", ""))
    os.makedirs(app.config["PORTAL_UPLOADS_DIR"], exist_ok=True)
    os.makedirs(app.config["PORTAL_VOICE_DIR"], exist_ok=True)
    app.config.setdefault("SESSION_COOKIE_HTTPONLY", True)
    app.config.setdefault("SESSION_COOKIE_SAMESITE", "Lax")
    if not app.debug:
        app.config.setdefault("SESSION_COOKIE_SECURE", True)
    app.permanent_session_lifetime = timedelta(hours=app.config["PORTAL_SESSION_HOURS"])

    main = Blueprint("portal_main", __name__, static_folder="static",
                     static_url_path="/static", template_folder="templates")
    @main.route("/")
    def index():
        if not current_user.is_authenticated or not _is_staff(current_user):
            return redirect(url_for("portal_auth.login"))
        return _home_for(current_user)
    @main.route("/uploaded/<path:filename>")
    def uploaded_file(filename):
        return send_from_directory(app.config["PORTAL_UPLOADS_DIR"], filename)

    @main.route("/whoami.json")
    def whoami_json():
        from flask import jsonify
        if current_user.is_authenticated and _is_staff(current_user):
            return jsonify(ok=True,
                           username=getattr(current_user, "username", ""),
                           role=getattr(current_user, "role", ""),
                           has_pin=bool(getattr(current_user, "pin_hash", None)),
                           name=getattr(current_user, "full_name", "") or getattr(current_user, "username", ""))
        return jsonify(ok=False), 401

    @main.route("/precache.json")
    def precache_json():
        """The full list of app pages to pull into the phone on Connect, so the
        whole PC app is mirrored on the device and opens offline. Role based."""
        from flask import jsonify
        if not (current_user.is_authenticated and _is_staff(current_user)):
            return jsonify(ok=False, urls=[]), 401
        role = getattr(current_user, "role", "")
        # endpoint names per role (the same screens the nav bar shows)
        names = ["portal_main.index", "portal_messages.chat",
                 "portal_auth.change_password"]
        by_role = {
            "admin": ["portal_admin.dashboard", "portal_admin.users",
                      "portal_admin.stock", "portal_admin.services",
                      "portal_admin.patients", "portal_admin.test_records",
                      "portal_pos.dashboard", "portal_pos.queue", "portal_pos.cart",
                      "portal_admin.earnings", "portal_admin.weekly_accounts",
                      "portal_admin.monthly_accounts", "portal_admin.reports",
                      "portal_admin.partnership", "portal_admin.backup_restore",
                      "portal_admin.settings"],
            "cashier": ["portal_pos.dashboard", "portal_pos.queue",
                        "portal_pos.cart", "portal_pos.my_sales"],
            "doctor": ["portal_clinic.doctor_queue", "portal_clinic.doctor_quick_rx",
                       "portal_clinic.nurse_tests", "portal_clinic.parked_cases",
                       "portal_admin.patients"],
            "nurse": ["portal_clinic.nurse_queue", "portal_clinic.nurse_rx_queue",
                      "portal_clinic.nurse_services_bill", "portal_clinic.nurse_tests",
                      "portal_clinic.parked_cases", "portal_clinic.nurse_register",
                      "portal_admin.patients"],
        }
        names += by_role.get(role, [])
        urls = []
        for n in names:
            try:
                urls.append(url_for(n))
            except Exception:
                pass
        # de-dup, keep order
        seen, out = set(), []
        for u in urls:
            if u not in seen:
                seen.add(u); out.append(u)
        return jsonify(ok=True, urls=out, count=len(out))

    @main.route("/manifest.webmanifest")
    def web_manifest():
        from flask import jsonify, request as _rq
        from .utils import get_setting
        root = url_prefix.rstrip("/") + "/"
        name = get_setting("clinic_name", app.config.get("PORTAL_CLINIC_NAME", "Ajose health App"))
        icon = lambda s: url_for("portal_main.static", filename="img/icon-%d.png" % s)
        data = {
            "name": name, "short_name": "AJOSE",
            "description": "Ajose health App",
            "start_url": root, "scope": root,
            # "browser" keeps it a normal web page: no install / "Open in app"
            # prompt. Offline still works (that comes from the service worker).
            "display": "browser",
            "background_color": "#ffffff", "theme_color": "#15804A",
            "icons": [
                {"src": icon(192), "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
                {"src": icon(512), "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
            ],
        }
        resp = jsonify(data)
        resp.headers["Content-Type"] = "application/manifest+json"
        # never cache the manifest, so the browser always reads the current
        # (browser, not installable) setting and stops offering "Open in app"
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        return resp

    @main.route("/sw.js")
    def service_worker():
        from flask import Response
        root = url_prefix.rstrip("/") + "/"
        static_root = url_prefix.rstrip("/") + "/static/"
        # Cache version: bump with any static change so old caches are cleared.
        try:
            _base = os.path.dirname(__file__)
            _ver = int(max(os.path.getmtime(os.path.join(_base, "static", d, f))
                           for d, fs in (("css", ["style.css"]),
                                         ("js", ["offline.js", "chat.js"]))
                           for f in fs
                           if os.path.exists(os.path.join(_base, "static", d, f))))
        except Exception:
            _ver = 1
        # Self-cleaning (kill-switch) service worker. The PC runs the server on
        # localhost (always reachable) and the phone uses its built-in offline
        # app, so page caching here is no longer needed and only caused a stale
        # "offline login" page and the Opera "Open in app" install. This worker
        # deletes every cache, unregisters itself, and reloads the page so the
        # browser goes back to talking to the live server directly.
        js = """
self.addEventListener('install', function(e){ self.skipWaiting(); });
self.addEventListener('activate', function(e){
  e.waitUntil((async function(){
    try {
      var keys = await caches.keys();
      await Promise.all(keys.map(function(k){ return caches.delete(k); }));
    } catch (x) {}
    try { await self.registration.unregister(); } catch (x) {}
  })());
});
// no fetch handler: the browser talks to the live server directly, nothing cached
"""
        resp = Response(js, mimetype="application/javascript")
        resp.headers["Service-Worker-Allowed"] = root
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    # ---- Offline app self-update: the phone pulls the latest offline copy ----
    # The APK keeps a built-in offline app, but when a phone is on the same
    # network as this PC it checks these two addresses and quietly updates its
    # offline copy, so new features reach every phone with no new APK to install.
    def _offline_app_path():
        return os.path.join(os.path.dirname(__file__), "offline_app", "index.html")

    @main.route("/offline-app/version")
    def offline_app_version():
        from flask import Response
        import hashlib
        try:
            with open(_offline_app_path(), "rb") as fh:
                ver = hashlib.sha1(fh.read()).hexdigest()[:12]
        except Exception:
            ver = ""
        r = Response(ver, mimetype="text/plain")
        r.headers["Cache-Control"] = "no-cache"
        return r

    @main.route("/offline-app/index.html")
    def offline_app_file():
        from flask import Response
        try:
            with open(_offline_app_path(), "r", encoding="utf-8") as fh:
                html = fh.read()
        except Exception:
            return ("offline app not found", 404)
        r = Response(html, mimetype="text/html")
        r.headers["Cache-Control"] = "no-cache"
        return r

    from .auth import bp as auth_bp
    from .admin import bp as admin_bp
    from .clinic import bp as clinic_bp
    from .pos import bp as pos_bp
    from .messages import bp as messages_bp
    from .api import bp as api_bp
    from .cloud import bp as cloud_bp
    from .utils import money, fmt_dt, get_setting

    blueprints = [(main,""),(auth_bp,""),(admin_bp,"/admin"),(clinic_bp,"/clinic"),
                  (pos_bp,"/pos"),(messages_bp,"/messages"),(api_bp,"/api"),(cloud_bp,"/cloud")]

    def _device_id_str(_app):
        try:
            from . import licence_guard as _lg
            return _lg.show(_lg.device_id(_app))
        except Exception:
            return ""

    def _branding():
        c=app.config
        # Version stamp for CSS/JS so browsers always load the latest after an
        # update (no stale cache / no manual hard-refresh needed). Uses the
        # newest modified time across the stylesheet and the scripts, so a change
        # to any of them busts the cache.
        try:
            _base=os.path.dirname(__file__)
            _files=[os.path.join(_base,"static","css","style.css"),
                    os.path.join(_base,"static","js","chat.js"),
                    os.path.join(_base,"static","js","cart.js"),
                    os.path.join(_base,"static","js","clock.js"),
                    os.path.join(_base,"static","js","autorefresh.js"),
                    os.path.join(_base,"static","js","autosave.js"),
                    os.path.join(_base,"static","js","offline.js"),
                    os.path.join(_base,"static","js","offline_db.js"),
                    os.path.join(_base,"static","js","offline_auth.js"),
                    os.path.join(_base,"static","js","webauthn.js"),
                    os.path.join(_base,"static","js","autoswitch.js")]
            asset_v=int(max(os.path.getmtime(f) for f in _files if os.path.exists(f)))
        except Exception:
            asset_v=0
        logo_fn=get_setting("logo_filename","") or ""
        is_custom=(get_setting("logo_custom","")=="1")
        if is_custom and logo_fn:
            # The admin's own uploaded logo lives in the uploads folder.
            logo_url=url_for("portal_main.uploaded_file",filename=logo_fn)+f"?v={logo_fn}"
            wm_url=logo_url
            try:
                from pathlib import Path as _P
                up=_P(c["PORTAL_UPLOADS_DIR"]); src=up/logo_fn; wm=up/"logo_watermark.png"
                if src.exists() and (not wm.exists() or wm.stat().st_mtime < src.stat().st_mtime):
                    from .logo_watermark import build_watermark
                    build_watermark(str(src), str(wm))
                if wm.exists():
                    wm_url=url_for("portal_main.uploaded_file",filename="logo_watermark.png")+f"?v={int(wm.stat().st_mtime)}"
            except Exception:
                wm_url=logo_url
        else:
            # Built-in AJOSE logo and its ready-made watermark, served from the
            # app's static files. These are always present, so the login logo and
            # the page watermark show everywhere, including online where the
            # uploads folder is wiped on restart.
            _imgdir=os.path.join(os.path.dirname(__file__),"static","img")
            def _sv(nm):
                p=os.path.join(_imgdir,nm)
                return int(os.path.getmtime(p)) if os.path.exists(p) else 0
            logo_url=url_for("portal_main.static",filename="img/ajose_logo.png")+f"?v={_sv('ajose_logo.png')}"
            if os.path.exists(os.path.join(_imgdir,"ajose_logo_watermark.png")):
                wm_url=url_for("portal_main.static",filename="img/ajose_logo_watermark.png")+f"?v={_sv('ajose_logo_watermark.png')}"
            else:
                wm_url=logo_url
        return dict(
            APP_NAME=c["PORTAL_APP_NAME"],
            CLINIC_NAME=get_setting("clinic_name",c["PORTAL_CLINIC_NAME"]),
            CLINIC_TAGLINE=get_setting("clinic_tagline",c["PORTAL_CLINIC_TAGLINE"]),
            CLINIC_ADDRESS=get_setting("clinic_address",c["PORTAL_CLINIC_ADDRESS"]),
            CLINIC_PHONE=get_setting("clinic_phone",c["PORTAL_CLINIC_PHONE"]),
            CLINIC_EMAIL=get_setting("clinic_email",""),
            CLINIC_WEBSITE=get_setting("clinic_website",""),
            CURRENCY=get_setting("currency_symbol",c["PORTAL_CURRENCY"]) or c["PORTAL_CURRENCY"],
            RECEIPT_HEADER=get_setting("receipt_header",""),
            RECEIPT_FOOTER=get_setting("receipt_footer","Thank you · Get well soon"),
            RECEIPT_MOTTO=get_setting("receipt_motto","Trusted Herbal Care for Total Wellness"),
            POWERED_BY="Engr. Isiaka Adigun. H.  ♦ Easyplenty ♦",
            LOGO_URL=logo_url,
            WATERMARK_URL=wm_url,
            ASSET_V=asset_v,
            APP_BUILD="Build 2026-12-18 v3.3 (offline)",
            APP_VERSION="3.3.0",
            READ_ONLY=bool(app.config.get("PORTAL_READONLY")),
            PORTAL_ONLINE=str(app.config.get("SQLALCHEMY_DATABASE_URI","")).startswith("postgresql"),
            ONLINE_URL=os.environ.get("PORTAL_ONLINE_URL","https://ajose-health.onrender.com/portal/"),
            HUB_URL=(get_setting("hub_url","") or os.environ.get("PORTAL_HUB_URL","")),
            DEVICE_ID=_device_id_str(app),
            PARKED_COUNT=_parked_count(),
            RX_PENDING_COUNT=_rx_pending_count())
    def _rx_pending_count():
        try:
            from flask_login import current_user
            if not current_user.is_authenticated:
                return 0
            if getattr(current_user, "role", None) not in ("admin", "cashier"):
                return 0
            from .models import Prescription
            return Prescription.query.filter_by(status="WAITING_CASHIER").count()
        except Exception:
            return 0
    def _parked_count():
        try:
            from flask_login import current_user
            if not current_user.is_authenticated:
                return 0
            if getattr(current_user, "role", None) not in ("nurse", "doctor"):
                return 0
            from .models import ParkedCase
            return ParkedCase.query.filter_by(staff_id=current_user.id).count()
        except Exception:
            return 0
    def _forbidden(_e):
        return render_template("portal/errors/403.html"), 403
    for bp, prefix in blueprints:
        bp.context_processor(_branding)
        bp.register_error_handler(403, _forbidden)
        app.register_blueprint(bp, url_prefix=f"{url_prefix}{prefix}")

    # ── Online backup copy: block every change, allow only sign in/out and the
    # sync receiver. Daily work always happens on the clinic PC, never here, so
    # the two copies can never clash. ─────────────────────────────────────────
    if app.config.get("PORTAL_READONLY"):
        from flask import request as _rq, flash as _flash, redirect as _rd
        _WRITE_OK = {"portal_auth.login", "portal_auth.logout", "portal_sync.push"}
        @app.before_request
        def _readonly_guard():
            if _rq.method in ("POST", "PUT", "PATCH", "DELETE"):
                if (_rq.endpoint or "") not in _WRITE_OK:
                    _flash("This is the online backup copy (view and print only). "
                           "Daily work is done on the clinic PC.", "info")
                    ref = _rq.referrer or (url_prefix.rstrip("/") + "/")
                    return _rd(ref)

    # ── First-time setup gate: a staff member whose account still needs setup
    # (admin just created or reset it, or they have no email yet) must add an
    # email and choose a new password before using anything else. ──────────────
    from flask import request as _rq2, redirect as _rd2, url_for as _uf2
    _SETUP_OK = {"portal_auth.complete_setup", "portal_auth.logout",
                 "portal_main.web_manifest", "portal_main.service_worker",
                 "portal_main.whoami_json",
                 # let an admin back up and restore even before finishing first
                 # time setup, so a fresh or reset admin can restore right away
                 "portal_admin.backup_restore", "portal_admin.restore",
                 "portal_admin.backup"}
    # ── Remote block (kill-switch): if this device is on the blocked list, stop
    # the whole app and show one message. Registered first so it beats every
    # other page. ──
    @app.before_request
    def _block_guard():
        try:
            from flask import request, Response
            p = request.path or ""
            if (p.endswith("/blocked.json") or p.endswith("/device-checkin")
                    or p.endswith("/activate") or "/static/" in p):
                return  # these must keep answering (report, activate, assets)
            from . import licence_guard as _lg
            state = _lg.activation_state(app)
            if state in ("blocked", "expired"):
                return Response(_lg.message_page(), mimetype="text/html")
            if state == "waiting":
                return Response(_lg.waiting_page(app), mimetype="text/html")
        except Exception:
            pass

    @app.route("/portal/activate", methods=["POST"])
    def _activate():
        from flask import request, redirect, Response
        from . import licence_guard as _lg
        typed = (request.form.get("code") or "").strip()
        day = _lg.try_code(app, typed)
        if day >= 0:
            return redirect("/portal/")
        return Response(_lg.waiting_page(app, "That code is not for this device."),
                        mimetype="text/html")

    @app.route("/portal/blocked.json")
    def _blocked_json():
        from flask import jsonify
        from . import licence_guard as _lg
        return jsonify({"blocked": _lg.is_blocked(app),
                        "id": _lg.show(_lg.device_id(app))})

    @app.route("/portal/device-checkin", methods=["POST"])
    def _device_checkin():
        # A phone reports its own ID so it appears in the Code Maker device list
        # and can be blocked on its own. The phone never holds the cloud secret;
        # this server forwards the check-in to the cloud script.
        from flask import request, jsonify
        from . import licence_guard as _lg
        data = request.get_json(silent=True) or {}
        pid = _lg.clean(data.get("id", ""))
        name = (data.get("name") or "AJOSE phone")[:60]
        phone_blocked = False
        approved = False
        until = 32767
        code = ""
        try:
            from .cloud import cloud_configured, _cloud_post
            if cloud_configured() and pid:
                j = _cloud_post("status", {"id": _lg.show(pid), "name": name, "kind": "phone"}, timeout=15)
                if j.get("ok"):
                    phone_blocked = bool(j.get("blocked"))
                    approved = bool(j.get("approved"))
                    until = j.get("until", 32767)
                    code = j.get("code", "")
        except Exception:
            pass
        return jsonify({"ok": True, "blocked": phone_blocked,
                        "server_blocked": _lg.is_blocked(app),
                        "approved": approved, "until": until, "code": code})

    # Keep the blocked state fresh: check at startup and every 15 seconds, so a
    # block (or unblock) from the Code Maker takes effect on this device almost
    # at once while it is online, instead of after a long wait.
    def _start_block_refresher():
        import threading
        from . import licence_guard as _lg
        def loop():
            import time
            while True:
                try:
                    with app.app_context():
                        _lg.refresh_block_state(app)
                except Exception:
                    pass
                time.sleep(15)
        try:
            with app.app_context():
                _lg.refresh_block_state(app)
        except Exception:
            pass
        threading.Thread(target=loop, daemon=True).start()
    if not app.config.get("_BLOCK_REFRESHER"):
        app.config["_BLOCK_REFRESHER"] = True
        _start_block_refresher()

    _auto_backup_state = {"running": False}

    @app.before_request
    def _daily_auto_backup_gate():
        # Once a day, the first authenticated staff request starts an automatic
        # backup (to the folder, and to Drive online). It runs in the background
        # so the staff member never waits, and the per-day guard keeps it to one
        # run a day.
        try:
            from flask_login import current_user
            if not (current_user.is_authenticated and _is_staff(current_user)):
                return
            if _auto_backup_state["running"]:
                return
            from .admin import _auto_backup_due, maybe_auto_backup
            if not _auto_backup_due():
                return
            _auto_backup_state["running"] = True
            import threading

            def _run():
                try:
                    with app.app_context():
                        maybe_auto_backup()
                except Exception:
                    pass
                finally:
                    _auto_backup_state["running"] = False

            threading.Thread(target=_run, daemon=True).start()
        except Exception:
            _auto_backup_state["running"] = False

    @app.before_request
    def _force_setup_gate():
        ep = _rq2.endpoint or ""
        if not ep.startswith("portal_"):
            return
        if ep in _SETUP_OK or ep.endswith(".static"):
            return
        if not (current_user.is_authenticated and _is_staff(current_user)):
            return
        needs = bool(getattr(current_user, "must_setup", False)) or \
                not (getattr(current_user, "email", "") or "").strip()
        if needs:
            return _rd2(_uf2("portal_auth.complete_setup"))

    # ── Sync receiver: the clinic PC pushes its data bundle here ──────────────
    from .sync import bp as sync_bp
    sync_bp.context_processor(_branding)
    app.register_blueprint(sync_bp, url_prefix=f"{url_prefix}/sync")

    app.jinja_env.filters["portal_money"]=money
    app.jinja_env.filters["portal_dt"]=fmt_dt

    # Background Google cloud sync (runs only while it is turned on in Settings).
    try:
        from .cloud import start_background
        start_background(app)
    except Exception:
        pass
    return app


def register_website_admin(app, url_prefix="/site-admin"):
    """Mount the website-management area (contact inbox + daily posts) onto
    the HOST site. Separate from the clinic portal; uses portal admin login.
    Call AFTER register_portal() so models and db are bound."""
    from .website import bp as website_bp
    app.register_blueprint(website_bp, url_prefix=url_prefix)
    return app
