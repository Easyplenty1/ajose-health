"""Clinic PC side of the online backup.

Builds a small bundle (a consistent snapshot of the database, plus any report
or upload files that changed since last time) and sends it to the online copy
so it can show and print the latest records from anywhere.

Runs on the clinic PC, usually every few minutes from a scheduled task, via:
    AJOSE_Portal.exe sync

Settings come from sync_config.ini in the data folder:
    [sync]
    online_url = https://your-online-copy.example.com
    secret     = the-same-secret-as-the-server

Uses only the Python standard library so it works inside the packaged app.
"""
import os
import io
import time
import json
import zipfile
import sqlite3
import secrets
import configparser
import urllib.request


def _cfg(data_dir):
    path = os.path.join(data_dir, "sync_config.ini")
    cp = configparser.ConfigParser()
    if os.path.exists(path):
        cp.read(path)
    url = (cp.get("sync", "online_url", fallback="") or "").strip().rstrip("/")
    secret = (cp.get("sync", "secret", fallback="") or "").strip()
    return path, url, secret


def _db_snapshot(db_path):
    """A consistent copy of the live SQLite DB (safe while it is in use):
    use SQLite's online backup to a temp file, then read its bytes."""
    tmp = db_path + ".snap"
    s = sqlite3.connect(db_path)
    try:
        d = sqlite3.connect(tmp)
        s.backup(d)
        d.close()
    finally:
        s.close()
    with open(tmp, "rb") as f:
        data = f.read()
    try:
        os.remove(tmp)
    except Exception:
        pass
    return data


def _changed_files(folder, since):
    out = []
    if not os.path.isdir(folder):
        return out
    for name in os.listdir(folder):
        p = os.path.join(folder, name)
        if os.path.isfile(p) and os.path.getmtime(p) > since:
            out.append((name, p))
    return out


def _post_multipart(url, headers, filename, filedata):
    boundary = "----AJOSE" + secrets.token_hex(8)
    body = io.BytesIO()
    body.write(("--%s\r\n" % boundary).encode())
    body.write(('Content-Disposition: form-data; name="bundle"; filename="%s"\r\n' % filename).encode())
    body.write(b"Content-Type: application/zip\r\n\r\n")
    body.write(filedata)
    body.write(("\r\n--%s--\r\n" % boundary).encode())
    data = body.getvalue()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "multipart/form-data; boundary=%s" % boundary)
    for k, v in headers.items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.getcode(), r.read().decode("utf-8", "ignore")


def run_push(data_dir, verbose=True):
    cfg_path, url, secret = _cfg(data_dir)
    if not url or not secret:
        if verbose:
            print("Online sync not set up yet. Edit", cfg_path,
                  "with your online_url and secret, then run sync again.")
        return 2

    db_path = os.path.join(data_dir, "ajose_portal.db")
    if not os.path.exists(db_path):
        if verbose:
            print("No database to send yet:", db_path)
        return 3

    stamp_path = os.path.join(data_dir, "sync_last_push.txt")
    try:
        since = float(open(stamp_path).read().strip())
    except Exception:
        since = 0.0

    uploads = os.path.join(data_dir, "portal_uploads")
    results = os.path.join(data_dir, "portal_test_results")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("ajose_portal.db", _db_snapshot(db_path))
        for name, p in _changed_files(uploads, since):
            try:
                z.write(p, "portal_uploads/" + name)
            except Exception:
                pass
        for name, p in _changed_files(results, since):
            try:
                z.write(p, "portal_test_results/" + name)
            except Exception:
                pass
    buf.seek(0)

    try:
        code, text = _post_multipart(url + "/portal/sync/push",
                                     {"X-Sync-Secret": secret},
                                     "ajose_sync.zip", buf.getvalue())
    except Exception as e:
        if verbose:
            print("Sync could not reach the online copy:", e)
        return 4

    if code == 200:
        try:
            with open(stamp_path, "w") as s:
                s.write(str(time.time()))
        except Exception:
            pass
        if verbose:
            print("Synced to online copy:", text)
        return 0
    if verbose:
        print("Online copy refused the sync:", code, text)
    return 5


if __name__ == "__main__":
    import sys
    d = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("AJOSE_DATA_DIR", ".")
    raise SystemExit(run_push(d))
