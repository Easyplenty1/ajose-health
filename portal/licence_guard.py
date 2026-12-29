"""Remote block (kill-switch) for the Ajose health App, compatible with the
Easyplenty Code Maker.

Each install has a Phone ID (the same 8-character format the Code Maker shows).
The app reads a blocked list from GitHub; if this install's ID is on the list,
the whole app stops and shows one message. The block is sticky: once a device
has seen that it is blocked, it stays blocked even with no internet, until the
ID is removed from the list and the device is online again.

The Phone ID uses only a public fingerprint (SHA-256), never the licensing
secret, so nothing secret is stored in this app.
"""
import os
import hashlib

ALPHA = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"   # matches Code Maker's Licence.ALPHA

# Where the blocked IDs live (one Phone ID per line). Same repo your Code Maker
# already uses; a dedicated file for AJOSE Health.
BLOCK_URL = os.environ.get(
    "AJOSE_BLOCKLIST_URL",
    "https://raw.githubusercontent.com/Easyplenty1/mycivil-control/main/blocked_ajose.txt")

BLOCK_MESSAGE = "AJOSE HEALTH NEED UPDATE"


# ───────────────────────── Phone ID (matches the Code Maker) ─────────────────
def _chars(h, n):
    v = 0
    for i in range(8):
        v = (v << 8) | h[i]
    return "".join(ALPHA[(v >> (59 - 5 * i)) & 31] for i in range(n))


def _check(s):
    total = sum((2 * i + 1) * ALPHA.index(c) for i, c in enumerate(s))
    return ALPHA[total % 32]


def phone_id(device_key):
    h = hashlib.sha256(("TOPS-ID|" + device_key).encode("utf-8")).digest()
    s = _chars(h, 7)
    return s + _check(s)


def clean(s):
    return "".join(c for c in (s or "").upper() if c.isalnum())


def show(s):
    s = clean(s)
    return s[:4] + "-" + s[4:] if len(s) == 8 else s


# ───────────────────────── stable per-install device key ────────────────────
def device_key(app):
    k = os.environ.get("PORTAL_DEVICE_KEY", "").strip()
    if k:
        return k
    # Online (cloud database): derive a stable key from the server secret, so the
    # online clinic keeps one ID across restarts without extra setup.
    uri = str(app.config.get("SQLALCHEMY_DATABASE_URI", ""))
    if uri.startswith("postgresql"):
        sk = app.config.get("SECRET_KEY", "")
        if sk and sk != "dev-only-change-me":
            return "online:" + sk
    # Durable key kept in the database, so the ID stays the same across restarts
    # on every platform (the online clinic's temp folder is wiped on restart, so
    # a file alone would change the ID and keep asking for activation).
    try:
        from .utils import get_setting
        v = (get_setting("device_key", "") or "").strip()
        if v:
            return v
    except Exception:
        pass
    # Local PC: a random key made once and kept in the data folder (and mirrored
    # into the database above so it never changes).
    try:
        path = os.path.join(app.instance_path, "device.key")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                v = fh.read().strip()
        else:
            import uuid
            v = uuid.uuid4().hex
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(v)
        if v:
            try:
                from .utils import set_setting
                set_setting("device_key", v)
            except Exception:
                pass
            return v
        return "ajose-device"
    except Exception:
        return "ajose-device"


def device_id(app):
    try:
        return phone_id(device_key(app))
    except Exception:
        return ""


# ───────────────────────── sticky blocked flag ──────────────────────────────
def _flag_path(app):
    return os.path.join(app.instance_path, "blocked.flag")


def is_blocked(app):
    try:
        with open(_flag_path(app), "r", encoding="utf-8") as fh:
            return fh.read().strip() == "1"
    except Exception:
        return False


def _set_flag(app, blocked):
    try:
        with open(_flag_path(app), "w", encoding="utf-8") as fh:
            fh.write("1" if blocked else "0")
    except Exception:
        pass


def _fetch_blocklist(timeout=8):
    import urllib.request
    req = urllib.request.Request(BLOCK_URL + ("?t=" + str(int(__import__("time").time()))),
                                 headers={"User-Agent": "AJOSE-Health"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def _device_label(app):
    """A readable name for this device in the Code Maker list."""
    try:
        from .utils import get_setting
        clinic = get_setting("clinic_name", "") or "AJOSE"
    except Exception:
        clinic = "AJOSE"
    uri = str(app.config.get("SQLALCHEMY_DATABASE_URI", ""))
    kind = "online" if uri.startswith("postgresql") else "pc"
    return f"{clinic} ({kind})", kind


def refresh_block_state(app):
    """Report this device to the central list and update the sticky blocked flag.

    Primary path: the Google cloud script (op 'status'), which also records the
    device so it shows up in the Code Maker. Fallback: the GitHub blocked list.
    If nothing can be reached, the last known state is kept (a blocked device
    stays blocked offline; a working device is never blocked just by a hiccup)."""
    mine = clean(device_id(app))
    name, kind = _device_label(app)
    # 1) Cloud script: check in + get blocked state in one call.
    try:
        from .cloud import cloud_configured, _cloud_post
        if cloud_configured():
            j = _cloud_post("status", {"id": show(mine), "name": name, "kind": kind}, timeout=15)
            if j.get("ok"):
                _set_flag(app, bool(j.get("blocked")))
                _apply_cloud_approval(app, j)
                return
    except Exception:
        pass
    # 2) Fallback: the public GitHub blocked list.
    try:
        text = _fetch_blocklist()
    except Exception:
        return  # keep last known state
    blocked = False
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        token = line.split()[0] if " " in line else line
        if clean(token) == mine:
            blocked = True
            break
    _set_flag(app, blocked)


# ───────────────────────── activation (approval + end date) ─────────────────
# A device is allowed only when it holds a valid signed code for its own ID. The
# code also carries the end day, so the device can lock itself offline when the
# day passes. The owner/admin approves a device (which hands it a code); existing
# installs that already have data are grandfathered so a rollout never locks them.
import json as _json_mod


def _act_path(app):
    return os.path.join(app.instance_path, "activation.json")


def read_activation(app):
    # Durable copy lives in the database (survives restarts and the online
    # clinic wiping its temp folder); the file is only an offline cache.
    try:
        from .utils import get_setting
        raw = get_setting("activation_blob", "")
        if raw:
            d = _json_mod.loads(raw)
            if isinstance(d, dict) and d.get("code"):
                return d
    except Exception:
        pass
    try:
        with open(_act_path(app), "r", encoding="utf-8") as fh:
            d = _json_mod.load(fh)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def write_activation(app, d):
    # Save to the database first (permanent on both PC and online), then keep a
    # file copy so the device still knows it is activated with no database handy.
    try:
        from .utils import set_setting
        set_setting("activation_blob", _json_mod.dumps(d))
    except Exception:
        pass
    try:
        os.makedirs(app.instance_path, exist_ok=True)
        with open(_act_path(app), "w", encoding="utf-8") as fh:
            _json_mod.dump(d, fh)
    except Exception:
        pass


def _store_code(app, code, until):
    write_activation(app, {"approved": True, "until": int(until), "code": clean(code)})


def _apply_cloud_approval(app, j):
    """When the cloud says this device is approved and gives its code, cache it so
    the device keeps working offline and self-locks on its end day."""
    try:
        from . import activation as _act
        if j.get("approved") and j.get("code"):
            code = j.get("code")
            until = j.get("until", 32767)
            # Only trust a code this device can actually verify, so an un-verifiable
            # code (e.g. the secret isn't configured here yet) never overwrites a
            # working state and locks the device.
            if _act.until_day(device_id(app), code) == until:
                _store_code(app, code, until)
    except Exception:
        pass


def _looks_existing(app):
    """True if this install already holds real data: then it is not a brand-new
    device and must never be stopped by the approval rollout."""
    try:
        from .models import Patient, Sale, StaffUser
        if Patient.query.first() is not None or Sale.query.first() is not None:
            return True
        if StaffUser.query.count() > 1:
            return True
    except Exception:
        pass
    return False


def ensure_activation(app):
    """Grandfather an existing install (one that already has data) with an endless
    code, so updating to the approval version never locks a working device."""
    try:
        from . import activation as _act
        d = read_activation(app)
        mine = device_id(app)
        ok = d.get("code") and d.get("until") is not None and \
            _act.until_day(mine, d.get("code")) == d.get("until")
        if not ok and _looks_existing(app):
            _store_code(app, _act.until_code(mine, _act.ENDLESS), _act.ENDLESS)
    except Exception:
        pass


def activation_state(app):
    """'blocked' | 'expired' | 'waiting' | 'ok'. Fails OPEN on any error so a bug
    never bricks the app."""
    try:
        if is_blocked(app):
            return "blocked"
        from . import activation as _act
        d = read_activation(app)
        code = d.get("code")
        until = d.get("until")
        if code and until is not None and _act.until_day(device_id(app), code) == until:
            if until >= _act.ENDLESS or _act.today() <= until:
                return "ok"
            return "expired"
        return "waiting"
    except Exception:
        return "ok"


def try_code(app, typed):
    """Enter a code by hand (offline fallback). Returns the end day, or -1."""
    try:
        from . import activation as _act
        day = _act.until_day(device_id(app), typed)
        if day >= 0:
            _store_code(app, typed, day)
        return day
    except Exception:
        return -1


# AJOSE emblem colour combination: gold, blue, green, white, red.
LOGO_COLORS = ["#F2C200", "#1558A0", "#15804A", "#FFFFFF", "#D84B2A"]


def _letter_spans(text):
    """Each letter as its own span: its own swing, staggered, in a logo colour."""
    out = []
    i = 0
    for ch in text:
        if ch == "\n":
            out.append("<br>")
            continue
        if ch == " ":
            out.append("<span class='sp'>&nbsp;</span>")
            continue
        col = LOGO_COLORS[i % len(LOGO_COLORS)]
        delay = (i % 12) * 0.09
        out.append(f"<span style='color:{col};animation-delay:{delay:.2f}s'>{ch}</span>")
        i += 1
    return "".join(out)


def message_page():
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>AJOSE Health</title><style>"
        "html,body{margin:0;height:100%;overflow:hidden}"
        "body{display:flex;align-items:center;justify-content:center;"
        "font-family:Segoe UI,Arial,sans-serif;"
        "background:radial-gradient(circle at 50% 38%,#0c3b6e,#08261c)}"
        ".msg{text-align:center;font-weight:800;font-size:7.5vw;line-height:1.5;"
        "letter-spacing:1px;white-space:nowrap}"
        ".msg span{display:inline-block;animation:sw 1.8s ease-in-out infinite;"
        "text-shadow:0 2px 12px rgba(0,0,0,.55)}"
        ".msg .sp{display:inline-block;width:.35em}"
        "@keyframes sw{0%,100%{transform:rotate(-12deg) translateY(0)}"
        "50%{transform:rotate(12deg) translateY(-6px)}}"
        "</style></head><body>"
        "<div class='msg'>" + _letter_spans("AJOSE HEALTH\nNEED UPDATE") + "</div>"
        "</body></html>"
    )


def waiting_page(app, error=""):
    """Shown on a new device that has not been approved yet. Offers the admin a way
    to approve it (from an approved device) and a code box as a fallback. It does
    NOT mention blocking."""
    try:
        did = show(device_id(app))
    except Exception:
        did = ""
    err = ("<p style='color:#ffd3d3;margin:.4rem 0'>" + error + "</p>") if error else ""
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>AJOSE Health</title><style>"
        "html,body{margin:0;min-height:100%;font-family:Segoe UI,Arial,sans-serif;"
        "background:radial-gradient(circle at 50% 30%,#0c3b6e,#08261c);color:#fff}"
        "body{display:flex;align-items:center;justify-content:center;padding:24px}"
        ".card{max-width:440px;width:100%;text-align:center}"
        ".leaf{font-size:40px}"
        "h1{font-size:22px;margin:.4rem 0}"
        "p{opacity:.92;line-height:1.5}"
        ".id{font-size:28px;font-weight:800;letter-spacing:2px;margin:.6rem 0;color:#F2C200}"
        "form{margin-top:18px}"
        "input{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:0;"
        "font-size:18px;text-align:center;letter-spacing:2px;text-transform:uppercase}"
        "button{margin-top:10px;width:100%;padding:12px;border:0;border-radius:10px;"
        "background:#15804A;color:#fff;font-size:17px;font-weight:700}"
        "small{opacity:.7;display:block;margin-top:14px}"
        "</style></head><body><div class='card'>"
        "<div class='leaf'>&#127807;</div>"
        "<h1>Waiting for approval</h1>"
        "<p>This device is new. Ask your admin to approve it. Give them this device number:</p>"
        "<div class='id'>" + did + "</div>"
        + err +
        "<form method='post' action='/portal/activate'>"
        "<input name='code' placeholder='Activation code (if you have one)' autocomplete='off'>"
        "<button type='submit'>Activate</button>"
        "</form>"
        "<small>It will open on its own once approved and online.</small>"
        "</div></body></html>"
    )
