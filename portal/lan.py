"""Local-network auto-connect for the AJOSE app.

Every AJOSE PC quietly announces itself on the local network (a small UDP
beacon) and listens for the others, so two or more clinic PCs find each other
on their own, with no address typed anywhere. Once they can see each other they
sync directly over the local network every minute (newest wins, nothing is
deleted), so they stay in step even with no internet. Phones find the PC the
same way, through the app's own listener.

This runs only on a PC copy (SQLite). The online clinic is behind the internet,
not on the local network, so it does not take part here.
"""
import json
import socket
import threading
import time
import urllib.request

BEACON_PORT = 50505          # UDP port the beacon is sent and heard on
BEACON_EVERY = 5             # seconds between beacons
PEER_FRESH = 120             # a peer is "in reach" if heard within this many seconds
SYNC_EVERY = 60             # seconds between local-network syncs

# id -> {"url":..., "name":..., "ts": last_seen_epoch}
PEERS = {}


def _my_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _broadcast_loop(myid, myname, port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    except Exception:
        pass
    while True:
        try:
            msg = json.dumps({
                "app": "ajose", "id": myid, "name": myname,
                "url": "http://%s:%d" % (_my_ip(), port),
            }).encode("utf-8")
            s.sendto(msg, ("255.255.255.255", BEACON_PORT))
        except Exception:
            pass
        time.sleep(BEACON_EVERY)


def _listen_loop(myid):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    except Exception:
        pass
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    except Exception:
        pass
    try:
        s.bind(("", BEACON_PORT))
    except Exception:
        return
    while True:
        try:
            data, addr = s.recvfrom(2048)
            j = json.loads(data.decode("utf-8"))
            if j.get("app") != "ajose":
                continue
            pid = str(j.get("id") or "")
            if not pid or pid == myid:
                continue
            url = j.get("url") or ("http://%s:5000" % addr[0])
            PEERS[pid] = {"url": url, "name": j.get("name") or "", "ts": time.time()}
        except Exception:
            pass


def _sync_loop(app, secret):
    from .cloud import apply_tables
    while True:
        time.sleep(SYNC_EVERY)
        now = time.time()
        peers = [p for p in list(PEERS.values()) if now - p["ts"] < PEER_FRESH]
        if not peers:
            continue
        try:
            with app.app_context():
                for p in peers:
                    try:
                        body = json.dumps({"secret": secret}).encode("utf-8")
                        req = urllib.request.Request(
                            p["url"] + "/portal/sync/lan-pull", data=body, method="POST",
                            headers={"Content-Type": "application/json"})
                        with urllib.request.urlopen(req, timeout=20) as r:
                            jj = json.loads(r.read().decode("utf-8"))
                        if jj.get("ok"):
                            apply_tables(jj.get("tables") or {})
                    except Exception:
                        pass
        except Exception:
            pass


def start_lan(app, port):
    """Start the beacon, the listener and the minute sync. PC only."""
    try:
        uri = str(app.config.get("SQLALCHEMY_DATABASE_URI", ""))
        if uri.startswith("postgresql"):
            return  # the online clinic is not on the local network
    except Exception:
        pass
    myid, name, secret = "ajose-pc", "AJOSE PC", "ajose2026"
    try:
        from . import licence_guard as lg
        from .cloud import get_cloud_config
        with app.app_context():
            myid = lg.clean(lg.device_id(app)) or myid
            try:
                name = (lg._device_label(app) or (name,))[0] or name
            except Exception:
                pass
            secret = get_cloud_config().get("secret") or secret
    except Exception:
        pass
    threading.Thread(target=_broadcast_loop, args=(myid, name, port), daemon=True).start()
    threading.Thread(target=_listen_loop, args=(myid,), daemon=True).start()
    threading.Thread(target=_sync_loop, args=(app, secret), daemon=True).start()
