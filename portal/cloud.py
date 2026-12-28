"""Google cloud sync for the PC.

The PC pushes its tables to the same Google Apps Script web app the phones use,
and applies back the merged rows, so the clinic PC and every phone share one
database over the internet. Rows merge by id, newest wins (updated_at in ms).
Settings and string keyed tables are left to the PC and phones directly; this
module syncs the core tables that all have integer id primary keys.
"""
import os, json, time, threading, urllib.request
from datetime import datetime, date

from flask import Blueprint, request, redirect, url_for, flash, render_template_string, current_app
from flask_login import login_required, current_user

from .models import (db, StaffUser, Patient, Visit, Vital, Prescription,
                     Stock, Service, Sale, SaleItem, TestRecord)
from .utils import role_required, audit

bp = Blueprint("portal_cloud", __name__)

# Baked in so every PC auto connects with no pasting. The admin can still change
# these on the Cloud sync page; a saved value there wins over these defaults.
# Online (Render) has no saved cloud_config.json (its disk is wiped on restart),
# so it reads the link and secret from environment variables when set. On the PC
# the admin can still change these on the Cloud page; a saved value wins.
DEFAULT_CLOUD_URL = os.environ.get("PORTAL_CLOUD_URL",
    "https://script.google.com/macros/s/AKfycbyZ5Qrg33Lwdq7slpiiPQP5KSLO8i5NHJvvawpgbZ_xYjrNyLJw78vejJQlRe6M_ESb/exec")
DEFAULT_CLOUD_SECRET = os.environ.get("PORTAL_CLOUD_SECRET", "ajose2026")
DEFAULT_CLOUD_ON = str(os.environ.get("PORTAL_CLOUD_ON", "1")).lower() not in ("0", "false", "no")

# cloud table name -> model. The cloud calls the staff table "users".
CLOUD_MODELS = [
    ("users", StaffUser), ("patients", Patient), ("visits", Visit),
    ("vitals", Vital), ("prescriptions", Prescription), ("stock", Stock),
    ("services", Service), ("sales", Sale), ("sale_items", SaleItem),
    ("test_records", TestRecord),
]


def _cfg_path():
    try:
        d = current_app.instance_path
    except Exception:
        d = os.path.dirname(__file__)
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return os.path.join(d, "cloud_config.json")


def get_cloud_config():
    try:
        with open(_cfg_path(), "r", encoding="utf-8") as fh:
            c = json.load(fh)
    except Exception:
        c = {}
    return {
        "url": c.get("url") or DEFAULT_CLOUD_URL,
        "secret": c.get("secret") or DEFAULT_CLOUD_SECRET,
        "on": bool(c.get("on", DEFAULT_CLOUD_ON)),
    }


def save_cloud_config(url, secret, on):
    data = {"url": (url or "").strip(), "secret": (secret or "").strip(), "on": bool(on)}
    with open(_cfg_path(), "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    return data


def _ms(v):
    """A millisecond timestamp from an iso string or number, else 0."""
    if v is None or v == "":
        return 0
    if isinstance(v, (int, float)):
        return int(v)
    try:
        return int(datetime.fromisoformat(str(v)).timestamp() * 1000)
    except Exception:
        return 0


def _row_to_dict(row):
    out = {}
    for col in row.__table__.columns:
        v = getattr(row, col.name)
        if isinstance(v, (datetime, date)):
            v = v.isoformat()
        out[col.name] = v
    # a sortable change time: the row's own updated_at if it has one, else created_at
    ua = out.get("updated_at")
    out["updated_at"] = _ms(ua) if ua is not None else _ms(out.get("created_at"))
    return out


def build_tables():
    tables = {}
    for name, m in CLOUD_MODELS:
        tables[name] = [_row_to_dict(r) for r in m.query.all()]
    return tables


def _coerce(m, data):
    """Build a column->value dict limited to the model's columns, typed right,
    with safe fills for NOT NULL columns the row omits."""
    cols = {c.name: c for c in m.__table__.columns}
    types = {}
    for c in m.__table__.columns:
        try:
            types[c.name] = c.type.python_type
        except (NotImplementedError, AttributeError):
            types[c.name] = None
    clean = {}
    for k, v in data.items():
        if k not in cols:
            continue
        py = types.get(k)
        if v is None or v == "":
            clean[k] = None if (v is None) else ("" if py not in (int, float, bool, datetime, date) else None)
            continue
        try:
            if py is datetime:
                if isinstance(v, str):
                    clean[k] = datetime.fromisoformat(v)
                elif isinstance(v, (int, float)):
                    clean[k] = datetime.utcfromtimestamp(float(v) / 1000.0)
                else:
                    clean[k] = v
            elif py is date and isinstance(v, str):
                clean[k] = date.fromisoformat(v)
            elif py is date and isinstance(v, (int, float)):
                clean[k] = datetime.utcfromtimestamp(float(v) / 1000.0).date()
            elif py is bool:
                clean[k] = bool(v)
            elif py is int:
                clean[k] = int(v)
            elif py is float:
                clean[k] = float(v)
            else:
                clean[k] = v
        except (ValueError, TypeError):
            clean[k] = v

    def _fallback(py):
        if py is bool:     return False
        if py is int:      return 0
        if py is float:    return 0.0
        if py is datetime: return datetime.utcnow()
        if py is date:     return date.today()
        return ""
    for c in m.__table__.columns:
        if c.primary_key:
            continue
        if (not c.nullable) and (clean.get(c.name) is None):
            clean[c.name] = _fallback(types.get(c.name))
    return clean


def apply_tables(tables):
    """Upsert cloud rows into the DB by id. Never deletes. Newest wins."""
    counts = {"added": 0, "updated": 0}
    for name, m in CLOUD_MODELS:
        rows = tables.get(name) or []
        if not rows:
            continue
        has_ua = "updated_at" in {c.name for c in m.__table__.columns}
        for row in rows:
            rid = row.get("id")
            if rid in (None, ""):
                continue
            obj = m.query.get(rid)
            incoming_ms = _ms(row.get("updated_at"))
            if obj is None:
                vals = _coerce(m, row)
                vals["id"] = rid
                db.session.add(m(**vals))
                counts["added"] += 1
            else:
                cur = _row_to_dict(obj)
                if incoming_ms < _ms(cur.get("updated_at")):
                    continue  # our copy is newer, keep it
                vals = _coerce(m, row)
                for k, v in vals.items():
                    if k == "id":
                        continue
                    setattr(obj, k, v)
                if has_ua and incoming_ms:
                    try: obj.updated_at = datetime.utcfromtimestamp(incoming_ms / 1000.0)
                    except Exception: pass
                counts["updated"] += 1
    db.session.commit()
    return counts


def _gen_path():
    try:
        d = current_app.instance_path
        os.makedirs(d, exist_ok=True)
    except Exception:
        d = os.path.dirname(__file__)
    return os.path.join(d, "cloud_reset_gen.txt")


def _get_applied_gen():
    try:
        with open(_gen_path(), "r", encoding="utf-8") as fh:
            return int((fh.read() or "0").strip() or "0")
    except Exception:
        return 0


def _set_applied_gen(n):
    try:
        with open(_gen_path(), "w", encoding="utf-8") as fh:
            fh.write(str(int(n)))
    except Exception:
        pass


def apply_tables_replace(tables):
    """Make the DB hold EXACTLY the given tables: delete every existing row in the
    synced tables, then load the given rows. This is how a master reset propagates
    deletions. Deletes are raw SQL in reverse dependency order (children first, so
    no foreign key is ever orphaned and the ORM never nulls a child row), inserts
    run in forward order (parents first)."""
    from sqlalchemy import text
    backend = db.engine.url.get_backend_name()
    is_sqlite = backend == "sqlite"
    is_pg = backend in ("postgresql", "postgres")
    if is_pg:
        db.session.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    for name, m in reversed(CLOUD_MODELS):
        db.session.execute(text('DELETE FROM "%s"' % m.__tablename__))
    db.session.flush()
    for name, m in CLOUD_MODELS:
        rows = tables.get(name) or []
        for row in rows:
            rid = row.get("id")
            if rid in (None, ""):
                continue
            vals = _coerce(m, row)
            vals["id"] = rid
            db.session.add(m(**vals))
    db.session.commit()


def force_reset_to_backup():
    """Push the current local DB to the cloud as the master copy (op 'replace'),
    which stamps a new generation so every other device adopts it. Call this right
    after loading the backup into the local DB."""
    try:
        j = _cloud_post("replace", {"tables": build_tables()}, timeout=120)
        if j.get("ok"):
            _set_applied_gen(int(j.get("reset_gen") or 0))
        return j
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _this_device():
    """This system's id/name/kind for the Code Maker device list, or None."""
    try:
        from flask import current_app
        from . import licence_guard as lg
        app = current_app._get_current_object()
        mine = lg.show(lg.clean(lg.device_id(app)))
        name, kind = lg._device_label(app)
        if mine:
            return {"id": mine, "name": name, "kind": kind}
    except Exception:
        pass
    return None


def sync_once():
    cfg = get_cloud_config()
    if not cfg["url"]:
        return {"ok": False, "error": "no cloud link set"}
    # First, see if a master reset happened. If the cloud's generation is newer
    # than what we've applied, adopt it wholesale (pull + replace, deletions and
    # all) and do NOT push our old rows, which would undo the reset.
    try:
        ping = _cloud_post("ping", {}, timeout=20)
        cloud_gen = int(ping.get("reset_gen") or 0)
    except Exception:
        cloud_gen = 0
    if cloud_gen and cloud_gen > _get_applied_gen():
        try:
            pull = _cloud_post("pull", {}, timeout=90)
            if pull.get("ok"):
                apply_tables_replace(pull.get("tables") or {})
                _set_applied_gen(cloud_gen)
                try: audit("CLOUD_RESET_APPLIED", f"gen={cloud_gen}")
                except Exception: pass
                return {"ok": True, "reset": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}
    dev = _this_device()
    body = {"secret": cfg["secret"], "op": "sync", "tables": build_tables()}
    if dev:
        body["device"] = dev          # so every synced system appears in Code Maker
    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(cfg["url"], data=payload, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            j = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return {"ok": False, "error": str(e)}
    if not j.get("ok"):
        return j
    counts = apply_tables(j.get("tables") or {})
    try: audit("CLOUD_SYNC", f"added={counts['added']} updated={counts['updated']}")
    except Exception: pass
    return {"ok": True, "counts": counts}


def cloud_configured():
    cfg = get_cloud_config()
    return bool(cfg.get("on") and cfg.get("url") and cfg.get("secret"))


def _cloud_post(op, extra, timeout=40):
    cfg = get_cloud_config()
    if not cfg.get("url"):
        return {"ok": False, "error": "no cloud link set"}
    body = {"secret": cfg["secret"], "op": op}
    body.update(extra or {})
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(cfg["url"], data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def cloud_save_file(name, mime, raw_bytes, folder="AJOSE Scans", timeout=60):
    """Upload a file's bytes to Google Drive through the cloud script.
    Returns the Drive file id, or None on any failure."""
    try:
        import base64
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        j = _cloud_post("savefile", {"name": name, "mime": mime,
                                     "folder": folder, "b64": b64}, timeout)
        return j.get("id") if j.get("ok") else None
    except Exception:
        return None


def cloud_list_backups(folder="AJOSE Backups", timeout=40):
    """List backup files in the Drive Backups folder, newest first. Each item:
    {id, name, mtime}. Returns [] on any failure."""
    try:
        j = _cloud_post("listbackups", {"folder": folder}, timeout)
        return (j.get("files") or []) if j.get("ok") else []
    except Exception:
        return []


def cloud_get_file(drive_id, timeout=60):
    """Fetch a file from Drive through the cloud script.
    Returns (bytes, mime, name) or None."""
    try:
        import base64
        j = _cloud_post("getfile", {"id": drive_id}, timeout)
        if not j.get("ok"):
            return None
        return (base64.b64decode(j.get("b64") or ""),
                j.get("mime") or "application/octet-stream",
                j.get("name") or "file")
    except Exception:
        return None


# ── background sync: every few minutes while cloud sync is on ──
_started = False
def start_background(app, every=180):
    global _started
    if _started:
        return
    _started = True
    def loop():
        while True:
            time.sleep(every)
            try:
                with app.app_context():
                    if get_cloud_config()["on"]:
                        sync_once()
            except Exception:
                pass
    threading.Thread(target=loop, daemon=True).start()


_PAGE = """
<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Google cloud sync</title>
<style>body{font-family:system-ui,Arial;max-width:640px;margin:24px auto;padding:0 14px;color:#143}
h2{color:#15804A}label{display:block;margin:12px 0 4px;font-weight:600}
input[type=text],input[type=password]{width:100%;padding:10px;border:1px solid #bcd;border-radius:8px}
.row{display:flex;gap:10px;margin-top:14px}button{padding:10px 16px;border:0;border-radius:8px;background:#15804A;color:#fff;font-size:15px}
button.sec{background:#eef5f0;color:#15804A;border:1px solid #cfe3d6}.muted{color:#789;font-size:13px}
.ok{background:#E7F3EC;color:#15804A;padding:10px;border-radius:8px;margin:10px 0}</style>
<h2>Google cloud sync</h2>
<p class="muted">Connect this PC to the same Google Web app the phones use. Use the same link and secret word everywhere.</p>
{% if msg %}<div class="ok">{{ msg }}</div>{% endif %}
<form method="post" action="{{ url_for('portal_cloud.save') }}">
  <label>Web app link</label>
  <input type="text" name="url" value="{{ cfg.url }}" placeholder="https://script.google.com/macros/s/.../exec">
  <label>Secret word</label>
  <input type="text" name="secret" value="{{ cfg.secret }}" placeholder="same word on every device">
  <label><input type="checkbox" name="on" {% if cfg.on %}checked{% endif %}> Turn on cloud sync (sync every few minutes)</label>
  <div class="row"><button type="submit">Save</button></div>
</form>
<form method="post" action="{{ url_for('portal_cloud.sync_now') }}" style="margin-top:10px">
  <button class="sec" type="submit">Sync now</button>
</form>
<p style="margin-top:16px"><a href="{{ url_for('portal_admin.backup_restore') }}">Back</a></p>
"""


@bp.route("/", methods=["GET"])
@login_required
@role_required("admin")
def home():
    return render_template_string(_PAGE, cfg=get_cloud_config(), msg=request.args.get("msg", ""))


@bp.route("/save", methods=["POST"])
@login_required
@role_required("admin")
def save():
    save_cloud_config(request.form.get("url", ""), request.form.get("secret", ""),
                      request.form.get("on") == "on")
    return redirect(url_for("portal_cloud.home", msg="Saved."))


@bp.route("/sync", methods=["POST"])
@login_required
@role_required("admin")
def sync_now():
    r = sync_once()
    if r.get("ok"):
        c = r.get("counts", {})
        return redirect(url_for("portal_cloud.home", msg=f"Synced. Added {c.get('added',0)}, updated {c.get('updated',0)}."))
    return redirect(url_for("portal_cloud.home", msg="Sync failed: " + str(r.get("error", "unknown"))))
