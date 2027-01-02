"""
AJOSE Staff Portal, on its own.

This runs ONLY the staff portal, with no public website in front of it.
Opening the site goes straight to the staff login. The portal is still the
same drop-in package in portal/ , so it can later be mounted inside a website
with register_portal() exactly as before.
"""
import os
from flask import Flask, redirect, url_for
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin

HERE = os.path.abspath(os.path.dirname(__file__))
db = SQLAlchemy()
login_manager = LoginManager()


class Customer(db.Model, UserMixin):
    # kept so the shared login manager has a non-staff fallback loader
    __tablename__ = "customers"
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(120), unique=True)


def _setup_device_folder(app):
    """On the PC (local, not the cloud database), keep scans and backups in a
    folder the user can see and sync: Documents\\AJOSE Health, with Scans and
    Backups inside. Created on first run. Existing scans are copied across once.
    Online (Postgres) has no such folder and uses Google Drive instead."""
    try:
        if str(app.config.get("SQLALCHEMY_DATABASE_URI", "")).startswith("postgresql"):
            return
        from pathlib import Path
        import shutil
        home = Path.home()
        docs = home / "Documents"
        base = (docs if docs.exists() else home) / "AJOSE Health"
        scans = base / "Scans"
        backups = base / "Backups"
        scans.mkdir(parents=True, exist_ok=True)
        backups.mkdir(parents=True, exist_ok=True)
        # Move existing scans from the old app folder into the new one, once.
        old = app.config.get("PORTAL_TESTS_DIR")
        if old and Path(old).resolve() != scans.resolve() and Path(old).exists():
            for f in Path(old).iterdir():
                try:
                    if f.is_file() and not (scans / f.name).exists():
                        shutil.copy2(f, scans / f.name)
                except Exception:
                    pass
        app.config["PORTAL_TESTS_DIR"] = str(scans)
        app.config["PORTAL_BACKUP_DIR"] = str(backups)
    except Exception as e:
        print("device folder note:", e)


def create_app():
    # Writable data folder. When the app is installed (e.g. Program Files), the
    # app folder is read-only, so the DB, uploads and reports must live elsewhere.
    # The launcher sets AJOSE_DATA_DIR; otherwise we use ./instance next to the app.
    data_dir = os.environ.get("AJOSE_DATA_DIR") or os.path.join(HERE, "instance")
    data_dir = os.path.abspath(data_dir)
    os.makedirs(data_dir, exist_ok=True)

    app = Flask(__name__, instance_path=data_dir)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-only-change-me")
    _db_url = os.environ.get("DATABASE_URL", "").strip()
    if _db_url:
        # Cloud hosts (Render/Neon/etc.) hand out "postgres://"; SQLAlchemy 2.x
        # needs "postgresql://". Normalise it so the same code runs on the PC
        # (SQLite) and on the host (Postgres) with no other change.
        if _db_url.startswith("postgres://"):
            _db_url = "postgresql://" + _db_url[len("postgres://"):]
        # Force the psycopg2 driver (the one this app ships). Newer SQLAlchemy
        # otherwise tries psycopg (v3), which isn't installed.
        if _db_url.startswith("postgresql://"):
            _db_url = "postgresql+psycopg2://" + _db_url[len("postgresql://"):]
        app.config["SQLALCHEMY_DATABASE_URI"] = _db_url
    else:
        app.config["SQLALCHEMY_DATABASE_URI"] = (
            "sqlite:///" + os.path.join(data_dir, "ajose_portal.db").replace("\\", "/"))
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

    db.init_app(app)
    login_manager.init_app(app)
    # When a logged-out session opens a page that needs login, send it to the
    # login screen instead of a raw "Unauthorized" error.
    login_manager.login_view = "portal_auth.login"
    login_manager.login_message = "Please log in to continue."
    login_manager.login_message_category = "info"

    # site root -> straight to the staff login
    @app.route("/")
    def home():
        return redirect(url_for("portal_main.index"))

    # Browsers request /favicon.ico at the domain root while loading — serve it
    @app.route("/favicon.ico")
    def _favicon():
        import os
        from flask import send_file, abort
        p = os.path.join(os.path.dirname(__file__), "portal", "static", "img", "favicon.ico")
        return send_file(p) if os.path.exists(p) else abort(404)

    from portal import register_portal, load_portal_user
    register_portal(app, db, login_manager, url_prefix="/portal")
    _setup_device_folder(app)

    @login_manager.user_loader
    def load_user(uid):
        if str(uid).startswith("staff:"):
            return load_portal_user(uid)
        return db.session.get(Customer, int(uid))

    with app.app_context():
        db.create_all()
        _ensure_columns(app)
        try:
            from portal import licence_guard as _lg
            # Grandfather BEFORE any auto-restore: a device that already has its own
            # data is an existing install and is never locked; a brand-new device
            # (empty now) still needs approval even if it restores a backup next.
            _lg.ensure_activation(app)
        except Exception as _e:
            print("activation grandfather note:", _e)
        _auto_restore_if_empty(app)   # before seeding admin, so an empty clinic loads its latest backup
        _ensure_admin(app)
        _install_default_logo(app)
        _backfill_test_prices(app)
    return app


def _auto_restore_if_empty(app):
    """On a brand-new or empty clinic, load the latest backup once (from the
    device Backups folder, or from Google Drive online) so the device is ready
    straight away. It NEVER runs when there is already data, so it can never
    overwrite real records. Runs before the admin is seeded, so the backup's own
    users load cleanly."""
    try:
        if str(os.environ.get("PORTAL_AUTO_RESTORE", "1")).lower() in ("0", "false", "no"):
            return
        from portal.models import Patient, Sale
        from portal.utils import get_setting, set_setting
        if get_setting("auto_restore_done", "") == "1":
            return
        if (Patient.query.count() or 0) > 0 or (Sale.query.count() or 0) > 0:
            set_setting("auto_restore_done", "1"); db.session.commit(); return
        data = _find_latest_backup(app)
        if not data:
            return   # nothing to restore yet; leave the flag unset so it tries again later
        n = _load_backup_into_empty_db(app, data)
        set_setting("auto_restore_done", "1"); db.session.commit()
        print(f"auto-restore: loaded latest backup into the empty clinic ({n} tables).")
    except Exception as e:
        try: db.session.rollback()
        except Exception: pass
        print("auto-restore note:", e)


def _find_latest_backup(app):
    """The newest backup as a dict: from Google Drive when online, else from the
    device Backups folder."""
    import json
    uri = str(app.config.get("SQLALCHEMY_DATABASE_URI", ""))
    if uri.startswith("postgresql"):
        try:
            from portal.cloud import cloud_list_backups, cloud_get_file, cloud_configured
            if cloud_configured():
                files = cloud_list_backups()
                if files:
                    got = cloud_get_file(files[0].get("id"))
                    if got:
                        return json.loads(got[0].decode("utf-8"))
        except Exception:
            pass
        return None
    try:
        from pathlib import Path
        bdir = app.config.get("PORTAL_BACKUP_DIR")
        if bdir and Path(bdir).exists():
            fs = sorted(Path(bdir).glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            if fs:
                return json.loads(fs[0].read_text(encoding="utf-8"))
    except Exception:
        pass
    return None


def _load_backup_into_empty_db(app, data):
    """Insert a backup's records into an empty database (no wipe needed). FK
    checks are relaxed so any table order is fine; sequences are reset on
    Postgres so later inserts don't collide."""
    from datetime import datetime as _dt, date as _d
    from portal.admin import BACKUP_TABLES
    from sqlalchemy import text as _text
    if (data.get("_meta") or {}).get("format") != "easyplenty-pos-backup":
        return 0
    ALIASES = {"staff_users": "users"}
    backend = db.engine.url.get_backend_name()
    is_sqlite = backend == "sqlite"
    is_pg = backend in ("postgresql", "postgres")
    loaded = 0
    with db.engine.begin() as conn:
        if is_sqlite:
            conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
        elif is_pg:
            conn.exec_driver_sql("SET CONSTRAINTS ALL DEFERRED")
        for m in BACKUP_TABLES:
            rows = data.get(m.__tablename__)
            if rows is None and m.__tablename__ in ALIASES:
                rows = data.get(ALIASES[m.__tablename__])
            if not rows:
                continue
            valid = {c.name for c in m.__table__.columns}
            types = {}
            for c in m.__table__.columns:
                try: types[c.name] = c.type.python_type
                except Exception: types[c.name] = None
            cleaned = []
            for row in rows:
                clean = {}
                for k, v in row.items():
                    if k not in valid:
                        continue
                    if v is None:
                        clean[k] = None; continue
                    py = types.get(k)
                    try:
                        if py is _dt and isinstance(v, str): clean[k] = _dt.fromisoformat(v)
                        elif py is _d and isinstance(v, str): clean[k] = _d.fromisoformat(v)
                        elif py is bool: clean[k] = bool(v)
                        elif py is int: clean[k] = int(v) if v != "" else 0
                        elif py is float: clean[k] = float(v) if v != "" else 0.0
                        else: clean[k] = v
                    except (ValueError, TypeError):
                        clean[k] = v
                cleaned.append(clean)
            if cleaned:
                cols = sorted(set().union(*[set(r.keys()) for r in cleaned]))
                collist = ", ".join(f'"{c}"' for c in cols)
                ph = ", ".join(f":{c}" for c in cols)
                for c in cleaned:
                    for col in cols:
                        if col not in c:
                            c[col] = None
                conn.execute(_text(f'INSERT INTO "{m.__tablename__}" ({collist}) VALUES ({ph})'), cleaned)
                loaded += 1
        if is_pg:
            for m in BACKUP_TABLES:
                pk = m.__mapper__.primary_key[0].name
                if pk == "key":
                    continue
                conn.exec_driver_sql(
                    f'SELECT setval(pg_get_serial_sequence(\'"{m.__tablename__}"\', \'{pk}\'), '
                    f'COALESCE((SELECT MAX("{pk}") FROM "{m.__tablename__}"), 1), true)')
        if is_sqlite:
            conn.exec_driver_sql("PRAGMA foreign_keys = ON")
    return loaded


def _ensure_admin(app):
    """On a brand-new, empty database (for example the first deploy to a cloud
    host), create the admin login so you can sign in. admin / 0000, and it asks
    for an email and a new password on first sign-in. Does nothing once any user
    exists, so it never touches an established database."""
    try:
        from portal.models import StaffUser
        if StaffUser.query.count() == 0:
            u = StaffUser(username="admin", role="admin",
                          full_name="Administrator", active=True)
            try:
                u.must_setup = True
            except Exception:
                pass
            u.set_password("0000")
            db.session.add(u)
            db.session.commit()
    except Exception as e:
        print("admin seed note:", e)


def _backfill_test_prices(app):
    """One-time: for test records already saved without a price, read the charge
    from the sale that was taken for that visit and show it as the test's price
    and payment, so the Test Records page and its total are correct for past
    records too. Runs once (guarded by a setting). Creates no new sales, so
    Earnings is not affected."""
    try:
        from portal.utils import get_setting, set_setting
        if get_setting("test_price_backfill_v1", "") == "done":
            return
        from portal.models import TestRecord, Sale
        sales = Sale.query.filter(Sale.visit_id.isnot(None)).all()
        by_visit = {}
        for s in sales:
            by_visit.setdefault(s.visit_id, s)  # first sale per visit
        for vid, s in by_visit.items():
            recs = (TestRecord.query.filter_by(visit_id=vid)
                    .order_by(TestRecord.id.asc()).all())
            first = True
            for r in recs:
                if r.sale_id is None:
                    r.sale_id = s.id
                r.is_paid = True
                if not r.payment_method:
                    r.payment_method = s.payment_method
                if not r.paid_at:
                    r.paid_at = s.created_at
                if first and not (r.price or 0):
                    r.price = float(s.total or 0)
                first = False
        set_setting("test_price_backfill_v1", "done")
        db.session.commit()
    except Exception:
        pass


def _ensure_columns(app):
    """Add new columns to existing databases (simple SQLite migration).
    Safe to run every start: only adds a column if it is missing. This uses
    SQLite's PRAGMA, so it is skipped on a cloud database (Postgres), where
    db.create_all() already creates every column on a fresh database."""
    uri = str(app.config.get("SQLALCHEMY_DATABASE_URI", ""))
    # Postgres (cloud) path: db.create_all() builds new tables but never alters
    # existing ones, so columns added after the first deploy must be added here.
    # ADD COLUMN IF NOT EXISTS is idempotent, so this is safe on every start.
    if uri.startswith("postgresql"):
        from sqlalchemy import text as _text
        pg_cols = [
            ("prescription_items", "dispensed_qty", "INTEGER"),
            ("prescription_items", "dispensed_unit", "VARCHAR(10)"),
            ("prescription_items", "dispensed_unit_price", "DOUBLE PRECISION"),
            ("test_records", "pdf_blob", "BYTEA"),
            ("test_records", "pdf_mime", "VARCHAR(80)"),
            ("test_records", "drive_file_id", "VARCHAR(80)"),
        ]
        try:
            for table, col, coltype in pg_cols:
                db.session.execute(_text(
                    f'ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {coltype}'))
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            print("pg column check note:", e)
        # Older cloud tables created these as short VARCHAR columns, but the app
        # now treats them as free text. A restore can carry longer legacy values
        # (e.g. imported notes), so widen them to TEXT. Safe/idempotent to re-run.
        pg_widen = [
            ("stock", "notes", "TEXT"),
            ("stock", "name", "VARCHAR(255)"),
            ("stock", "category", "VARCHAR(120)"),
            ("patients", "notes", "TEXT"),
            ("visits", "notes", "TEXT"),
            ("prescription_items", "dosage", "VARCHAR(255)"),
        ]
        for table, col, coltype in pg_widen:
            try:
                db.session.execute(_text(
                    f'ALTER TABLE {table} ALTER COLUMN {col} TYPE {coltype}'))
                db.session.commit()
            except Exception as e:
                db.session.rollback()
                print(f"pg widen note ({table}.{col}):", e)
        return
    if not uri.startswith("sqlite"):
        return
    from sqlalchemy import text as _text
    wanted = [("test_records", "measurements_json", "TEXT"),
              ("test_records", "hand_json", "TEXT"),
              ("test_records", "report_identity", "TEXT"),
              ("test_records", "report_sig", "TEXT"),
              ("visits", "sent_doctor_at", "DATETIME"),
              ("visits", "doctor_seen_at", "DATETIME"),
              ("visits", "kind", "VARCHAR(12)"),
              ("staff_users", "pin_hash", "VARCHAR(255)"),
              ("idem_keys", "created_patient_id", "INTEGER"),
              ("idem_keys", "created_visit_id", "INTEGER"),
              ("staff_users", "must_setup", "BOOLEAN DEFAULT 0"),
              ("stock", "updated_at", "DATETIME"),
              ("staff_users", "updated_at", "DATETIME"),
              ("prescriptions", "status", "VARCHAR(20) DEFAULT 'DRAFT'"),
              ("prescriptions", "sale_id", "INTEGER"),
              ("prescriptions", "paid_at", "DATETIME"),
              ("prescription_items", "dispensed_qty", "INTEGER"),
              ("prescription_items", "dispensed_unit", "VARCHAR(10)"),
              ("prescription_items", "dispensed_unit_price", "FLOAT"),
              ("test_records", "pdf_blob", "BLOB"),
              ("test_records", "pdf_mime", "VARCHAR(80)"),
              ("test_records", "drive_file_id", "VARCHAR(80)")]
    try:
        for table, col, coltype in wanted:
            rows = db.session.execute(_text(f"PRAGMA table_info({table})")).fetchall()
            names = {r[1] for r in rows}
            if names and col not in names:
                db.session.execute(_text(f"ALTER TABLE {table} ADD COLUMN {col} {coltype}"))
        db.session.commit()
    except Exception as e:
        print("column check note:", e)


# Bump this whenever the bundled ajose_logo.png changes, so devices that are
# still on the built-in logo (admin never uploaded their own) pick up the new
# one automatically on the next start. A logo the admin uploads in Settings is
# marked custom and is NEVER overwritten by this.
LOGO_VERSION = "2026-12-26"


def _install_default_logo(app):
    """Install the bundled AJOSE logo as the clinic logo so it shows on the
    header, login, receipt watermark, slips and documents with no upload.

    - First run (no logo yet): install it.
    - Later runs: if the admin has NOT uploaded their own logo (not marked
      custom) and the bundled logo has changed since last time, refresh it, so
      a new app version updates the logo on every device by itself.
    - A logo uploaded in Settings is marked custom and is left untouched here.
    """
    try:
        import os, sys, shutil
        from portal.utils import get_setting, set_setting
        have = get_setting("logo_filename", "")
        is_custom = get_setting("logo_custom", "") == "1"
        cur_ver = get_setting("logo_src_version", "")
        updir = app.config["PORTAL_UPLOADS_DIR"]
        # Is the saved logo file actually present on disk? On cloud hosts
        # (Render, etc.) the uploads folder is wiped on every restart while the
        # database keeps the setting, so the file can be gone even though a name
        # is saved. In that case we must re-install, not skip.
        have_file = bool(have) and os.path.exists(os.path.join(updir, have))
        # Admin's own uploaded logo and its file is present: leave it alone.
        if is_custom and have_file:
            return
        # Built-in logo already up to date and its file is present: nothing to do.
        if (not is_custom) and have and cur_ver == LOGO_VERSION and have_file:
            return
        candidates = []
        if getattr(sys, "_MEIPASS", None):
            candidates.append(os.path.join(sys._MEIPASS, "portal", "static", "img", "ajose_logo.png"))
        candidates.append(os.path.join(app.root_path, "portal", "static", "img", "ajose_logo.png"))
        candidates.append(os.path.join(os.path.dirname(__file__), "portal", "static", "img", "ajose_logo.png"))
        src = next((c for c in candidates if os.path.exists(c)), None)
        if src:
            os.makedirs(updir, exist_ok=True)
            shutil.copy(src, os.path.join(updir, "logo.png"))
            # Drop any stale watermark so it rebuilds from the new logo.
            try:
                wm = os.path.join(updir, "logo_watermark.png")
                if os.path.exists(wm):
                    os.remove(wm)
            except Exception:
                pass
            set_setting("logo_filename", "logo.png")
            set_setting("logo_src_version", LOGO_VERSION)
            # The uploaded custom file was lost (e.g. cloud restart); we are back
            # on the built-in logo, so reflect that rather than point at a gone file.
            set_setting("logo_custom", "")
            db.session.commit()
    except Exception:
        pass


def _lan_ip():
    """Best-effort local network IP of this PC (e.g. 192.168.x.x), so other
    devices on the same Wi-Fi know what address to open."""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))     # no data sent; just picks the LAN route
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


if __name__ == "__main__":
    import sys
    PORT = int(os.environ.get("PORT", "5000"))

    # "reset-admin" mode: reset the admin login to admin / 0000 so a locked out
    # admin can get back in (for example after a restore). Works in the exe too.
    if len(sys.argv) > 1 and sys.argv[1].lower().replace("-", "") in ("resetadmin", "reset"):
        app = create_app()
        from portal.models import db as _db, StaffUser as _SU
        with app.app_context():
            u = _SU.query.filter_by(username="admin").first()
            if not u:
                u = _SU(username="admin", role="admin", full_name="Administrator", active=True)
                _db.session.add(u)
                print("No admin was found, so a new one was created.")
            u.role = "admin"; u.active = True
            try: u.must_setup = False
            except Exception: pass
            u.set_password("0000")
            _db.session.commit()
            print("")
            print("Done. Sign in with:   admin   /   0000")
            print("Then change the password in Settings.")
        try:
            input("\nPress Enter to close...")
        except Exception:
            pass
        sys.exit(0)

    # "open" mode: the desktop icon. The server runs always in the background,
    # so this only opens the app in the browser. It makes sure the server is up
    # first (nudging its startup task if needed) and never starts a second one.
    if len(sys.argv) > 1 and sys.argv[1].lower() == "open":
        import socket, time, webbrowser, subprocess

        def _up():
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM); s.settimeout(0.4)
            try:
                s.connect(("127.0.0.1", PORT)); s.close(); return True
            except Exception:
                s.close(); return False

        if not _up():
            try:
                subprocess.run(["schtasks", "/run", "/tn", "AJOSE Staff Portal"],
                               creationflags=0x08000000)
            except Exception:
                pass
            for _ in range(60):   # wait up to ~15s for the server
                if _up():
                    break
                time.sleep(0.25)
        webbrowser.open(f"http://localhost:{PORT}/portal/login")
        sys.exit(0)

    ip = _lan_ip()
    print("\n  ================================================")
    print("    AJOSE STAFF PORTAL is running")
    print("  ------------------------------------------------")
    print(f"    On THIS computer : http://localhost:{PORT}")
    print(f"    On other devices : http://{ip}:{PORT}")
    print("    (phones/PCs must be on the SAME Wi-Fi/router)")
    print("    If other devices still cannot open it, allow")
    print("    Python through Windows Firewall (Private network).")
    print("  ================================================\n")
    # Open the browser automatically, but ONLY once the server is actually
    # ready, so the first launch never shows "localhost refused to connect".
    import threading, time, socket, webbrowser

    def _open_when_ready():
        for _ in range(120):  # up to ~30s
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM); s.settimeout(0.4)
            try:
                s.connect(("127.0.0.1", PORT)); s.close()
                webbrowser.open(f"http://localhost:{PORT}/portal/login"); return
            except Exception:
                s.close(); time.sleep(0.25)

    threading.Thread(target=_open_when_ready, daemon=True).start()

    # host 0.0.0.0 makes the portal reachable from other devices on the
    # network, not just this PC. For an always-on shared server, prefer the
    # production server (waitress) which is steadier for all-day running; fall
    # back to the built-in server if waitress is not available.
    _app = create_app()
    # Find and connect to other AJOSE computers on the same local network, and
    # let phones find this PC, with no address typed anywhere.
    try:
        from portal.lan import start_lan
        start_lan(_app, PORT)
    except Exception as _e:
        print("Local-network auto-connect note:", _e)
    try:
        from waitress import serve as _waitress_serve
        _waitress_serve(_app, host="0.0.0.0", port=PORT, threads=8)
    except Exception:
        _app.run(host="0.0.0.0", port=PORT, debug=False)
