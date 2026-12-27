"""Staff messaging — text + voice notes between users."""
import os
import time
import uuid
from datetime import datetime
from flask import (Blueprint, render_template, request, jsonify, send_from_directory,
                   current_app, url_for, abort)
from flask_login import login_required, current_user
from sqlalchemy import or_, and_

from .models import db, StaffUser, Message
from .utils import audit

bp = Blueprint("portal_messages", __name__)


# ─────────────────── PAGE ──────────────────────────────────────────
@bp.route("/")
@login_required
def chat():
    contacts = StaffUser.query.filter(
        StaffUser.id != current_user.id, StaffUser.active == True
    ).order_by(StaffUser.full_name).all()
    return render_template("portal/messages/chat.html", contacts=contacts)


# ─────────────────── JSON: contacts list with unread counts ────────
@bp.route("/contacts.json")
@login_required
def contacts_json():
    # Two separate queries — works on BOTH SQLite and PostgreSQL.
    users = StaffUser.query.filter(StaffUser.id != current_user.id,
                              StaffUser.active == True).all()

    unread_rows = db.session.query(
        Message.sender_id, db.func.count(Message.id)
    ).filter(
        Message.recipient_id == current_user.id,
        Message.read_at.is_(None),
    ).group_by(Message.sender_id).all()
    unread_map = {sid: int(n) for sid, n in unread_rows}

    out = [{"id": u.id, "name": u.full_name, "role": u.role,
            "unread": unread_map.get(u.id, 0)} for u in users]
    out.sort(key=lambda x: (-x["unread"], x["name"].lower()))
    total = sum(c["unread"] for c in out)
    return jsonify(contacts=out, total_unread=total)


# ─────────────────── JSON: thread with one user ────────────────────
@bp.route("/thread/<int:other_id>.json")
@login_required
def thread_json(other_id):
    other = db.session.get(StaffUser, other_id) or abort(404)
    msgs = Message.query.filter(
        or_(and_(Message.sender_id == current_user.id,
                 Message.recipient_id == other_id),
            and_(Message.sender_id == other_id,
                 Message.recipient_id == current_user.id))
    ).order_by(Message.id).limit(500).all()

    # Mark theirs as both delivered (just in case) and read
    now = datetime.utcnow()
    Message.query.filter(
        Message.sender_id == other_id,
        Message.recipient_id == current_user.id,
        Message.delivered_at.is_(None),
    ).update({"delivered_at": now}, synchronize_session=False)
    Message.query.filter(
        Message.sender_id == other_id,
        Message.recipient_id == current_user.id,
        Message.read_at.is_(None),
    ).update({"read_at": now}, synchronize_session=False)
    db.session.commit()

    out = []
    for m in msgs:
        out.append({
            "id": m.id,
            "outgoing": m.sender_id == current_user.id,
            "body": m.body,
            "audio_url": (url_for("portal_messages.voice_file", filename=m.audio_path)
                          if m.audio_path else None),
            "duration": m.duration_seconds,
            "time": m.created_at.strftime("%H:%M") if m.created_at else "",
            "date": m.created_at.strftime("%Y-%m-%d") if m.created_at else "",
            "status": m.status,   # 'sent' | 'delivered' | 'seen'
        })
    return jsonify(messages=out, contact={"id": other.id,
                                          "name": other.full_name,
                                          "role": other.role})


# ─────────────────── JSON: send text ───────────────────────────────
@bp.route("/send", methods=["POST"])
@login_required
def send():
    data = request.get_json(silent=True) or {}
    rid = data.get("recipient_id")
    body = (data.get("body") or "").strip()
    if not rid or not body:
        return jsonify(ok=False, error="Missing recipient or body."), 400
    if not db.session.get(StaffUser, int(rid)):
        return jsonify(ok=False, error="Recipient not found."), 404
    m = Message(sender_id=current_user.id, recipient_id=int(rid), body=body)
    db.session.add(m)
    db.session.commit()
    audit("MSG_SEND", f"to={rid} text")
    return jsonify(ok=True, id=m.id)


# ─────────────────── multipart: send voice ─────────────────────────
@bp.route("/send-voice", methods=["POST"])
@login_required
def send_voice():
    rid = request.form.get("recipient_id")
    duration = request.form.get("duration") or "0"
    f = request.files.get("audio")
    if not rid or not f:
        return jsonify(ok=False, error="Missing recipient or audio."), 400
    if not db.session.get(StaffUser, int(rid)):
        return jsonify(ok=False, error="Recipient not found."), 404
    # Pick safe extension
    ext = ".webm"
    if f.mimetype:
        if "ogg" in f.mimetype: ext = ".ogg"
        elif "mp4" in f.mimetype or "m4a" in f.mimetype: ext = ".m4a"
        elif "wav" in f.mimetype: ext = ".wav"
    fname = f"v_{current_user.id}_{int(time.time()*1000)}_{uuid.uuid4().hex[:6]}{ext}"
    path = os.path.join(current_app.config["PORTAL_VOICE_DIR"], fname)
    f.save(path)
    try:
        dur = float(duration)
    except (TypeError, ValueError):
        dur = 0.0
    m = Message(sender_id=current_user.id, recipient_id=int(rid),
                audio_path=fname, duration_seconds=dur)
    db.session.add(m)
    db.session.commit()
    audit("MSG_SEND", f"to={rid} voice {dur:.1f}s")
    return jsonify(ok=True, id=m.id,
                   audio_url=url_for("portal_messages.voice_file", filename=fname))


@bp.route("/voice/<path:filename>")
@login_required
def voice_file(filename):
    return send_from_directory(current_app.config["PORTAL_VOICE_DIR"], filename)
