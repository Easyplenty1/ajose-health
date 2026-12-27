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
    # Local PC: a random key made once and kept in the data folder.
    try:
        path = os.path.join(app.instance_path, "device.key")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                v = fh.read().strip()
                if v:
                    return v
        import uuid
        v = uuid.uuid4().hex
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(v)
        return v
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


def message_page():
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>AJOSE Health</title></head>"
        "<body style='margin:0;min-height:100vh;display:flex;align-items:center;"
        "justify-content:center;background:#0f3d24;color:#fff;"
        "font-family:Segoe UI,Arial,sans-serif;text-align:center'>"
        "<div style='padding:28px'>"
        "<div style='font-size:26px;font-weight:800;letter-spacing:1px'>"
        + BLOCK_MESSAGE +
        "</div></div></body></html>"
    )
