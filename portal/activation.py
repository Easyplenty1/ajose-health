"""AJOSE activation codes — the SAME scheme as the Easyplenty Code Maker.

A device shows its 8-character ID. The Code Maker turns that ID + an end date
into a 12-character code (XXXX-XXXX-XXXX). The device verifies the code offline
with the shared secret and reads the end date out of it, so it can lock itself
when the date passes with no internet. "Endless" codes never expire.

This mirrors Licence.java in the Code Maker exactly, so a code made there opens
AJOSE here. act string for AJOSE = "AJ-ACT-1".
"""
import hmac
import hashlib
import time

ALPHA = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
ACT = "AJ-ACT-1"


def _load_secret():
    """The secret never lives in the public repo. The online clinic supplies it
    through the PORTAL_ACT_SECRET env var (hex); the private PC/test kits carry it
    in the local _actsecret module. If neither is present, code checks simply fail."""
    import os
    import binascii
    h = (os.environ.get("PORTAL_ACT_SECRET", "") or "").strip()
    if h:
        try:
            return binascii.unhexlify(h)
        except Exception:
            pass
    try:
        from ._actsecret import P1, P2
        return bytes(((a & 0xff) ^ (b & 0xff)) for a, b in zip(P1, P2))
    except Exception:
        return b""


_SECRET = _load_secret()

DAY0 = 20454            # 1 Jan 2026 as days since 1 Jan 1970
ENDLESS = 32767         # paid for life
OLD_END = 454           # 31 Mar 2027: codes made before Dec 2026


def _chars(h, n):
    v = 0
    for i in range(8):
        v = (v << 8) | h[i]
    return "".join(ALPHA[(v >> (59 - 5 * i)) & 31] for i in range(n))


def _check(s):
    total = sum((2 * i + 1) * ALPHA.index(c) for i, c in enumerate(s))
    return ALPHA[total % 32]


def clean(s):
    return "".join(c for c in (s or "").upper() if c.isalnum())


def show(s):
    s = clean(s)
    if len(s) == 8:
        return s[:4] + "-" + s[4:]
    if len(s) == 12:
        return s[:4] + "-" + s[4:8] + "-" + s[8:]
    return s


def valid_id(i):
    i = clean(i)
    return len(i) == 8 and all(c in ALPHA for c in i) and _check(i[:7]) == i[7]


def _enc3(n):
    return ALPHA[(n >> 10) & 31] + ALPHA[(n >> 5) & 31] + ALPHA[n & 31]


def _dec3(s):
    v = 0
    for i in range(3):
        k = ALPHA.find(s[i])
        if k < 0:
            return -1
        v = (v << 5) | k
    return v


def until_code(id_, day, act=ACT):
    mac = hmac.new(_SECRET, (act + "E|" + clean(id_) + "|" + str(day)).encode("utf-8"),
                   hashlib.sha256).digest()
    return _enc3(day) + _chars(mac, 9)


def until_day(id_, typed, act=ACT):
    """The last day the typed code works for this ID, or -1 if it is not valid."""
    t = clean(typed)
    if len(t) == 12:
        day = _dec3(t[:3])
        if day < 0:
            return -1
        return day if hmac.compare_digest(until_code(id_, day, act), t) else -1
    return -1


def today():
    now = time.time()
    lt = time.localtime(now)
    # days since DAY0 in local time
    secs = int(now) + lt.tm_gmtoff
    return secs // 86400 - DAY0


def date_text(day):
    if day >= ENDLESS:
        return "no end date"
    import datetime
    d = datetime.date(1970, 1, 1) + datetime.timedelta(days=DAY0 + day)
    return d.strftime("%d %b %Y")
