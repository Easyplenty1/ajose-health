"""Small JSON endpoints for live UI: catalog search, unread badge, etc."""
from flask import Blueprint, jsonify, request
from flask_login import login_required, current_user
from sqlalchemy import or_, and_

from .models import db, Stock, Service, Message
from .utils import role_required

bp = Blueprint("portal_api", __name__)


@bp.route("/catalog")
@login_required
@role_required("admin", "cashier")
def catalog():
    """Search across active stock (bottle + piece) for the cashier POS.
    Services are NOT included here — they live in the nurse Services Bill."""
    q = (request.args.get("q") or "").strip()
    like = f"%{q}%"
    out = []
    sq = Stock.query.filter(Stock.active == True)
    if q:
        sq = sq.filter(or_(Stock.name.ilike(like), Stock.category.ilike(like)))
    for s in sq.order_by(Stock.name).limit(200).all():
        pcs_per_btl = int(s.pcs_per_bottle or 0)
        # Bottle row
        if (s.bottle_qty or 0) > 0:
            out.append({"type": "STOCK", "kind": "BOTTLE",
                        "id": s.id, "name": f"{s.name} (bottle)",
                        "qty": s.bottle_qty, "price": float(s.unit_price or 0),
                        "reorder": int(s.reorder_level or 0),
                        "category": s.category or ""})
        # Piece row — show whenever the product is splittable.
        is_splittable = pcs_per_btl > 1
        total_pieces_obtainable = (s.piece_qty or 0) + (s.bottle_qty or 0) * pcs_per_btl
        if is_splittable and total_pieces_obtainable > 0:
            piece_price = float(s.piece_price or 0)
            if piece_price <= 0:
                piece_price = round(float(s.unit_price or 0) / pcs_per_btl, 2)
            out.append({"type": "STOCK", "kind": "PIECE",
                        "id": s.id, "name": f"{s.name} (piece)",
                        "qty": total_pieces_obtainable,
                        "loose": s.piece_qty or 0,
                        "from_bottles": (s.bottle_qty or 0) * pcs_per_btl,
                        "price": piece_price,
                        "reorder": int(s.reorder_level or 0) * pcs_per_btl,
                        "category": s.category or ""})
    return jsonify(items=out)


# Services-only catalog used by the Nurse Services Bill page
@bp.route("/services-catalog")
@login_required
@role_required("admin", "nurse")
def services_catalog():
    q = (request.args.get("q") or "").strip()
    like = f"%{q}%"
    svq = Service.query.filter(Service.active == True)
    if q:
        svq = svq.filter(Service.name.ilike(like))
    out = []
    for sv in svq.order_by(Service.name).limit(200).all():
        out.append({"type": "SERVICE", "kind": None, "id": sv.id, "name": sv.name,
                    "qty": None, "price": float(sv.price), "category": sv.category or ""})
    return jsonify(items=out)


@bp.route("/unread-count")
@login_required
def unread_count():
    """Returns:
      unread        — total unread count
      max_id        — id of the newest unread message (so the client can
                       tell when a NEW one has arrived since last poll)
      latest_from   — full_name of the most-recent unread sender
      latest_role   — role of that sender
      latest_preview— first 60 chars of the message body, or '🎤 Voice note'

    Side effect: marks any undelivered messages as delivered now (since the
    recipient's browser is online and is asking). This drives the ✓✓ tick.
    """
    from .models import StaffUser
    from datetime import datetime as _dt
    # Mark anything heading to me as 'delivered' now if it wasn't already
    Message.query.filter(
        Message.recipient_id == current_user.id,
        Message.delivered_at.is_(None),
    ).update({"delivered_at": _dt.utcnow()}, synchronize_session=False)
    db.session.commit()

    base = Message.query.filter(
        Message.recipient_id == current_user.id,
        Message.read_at.is_(None),
    )
    n = base.count()
    latest = base.order_by(Message.id.desc()).first()
    out = {"unread": int(n), "max_id": 0,
           "latest_from": "", "latest_role": "", "latest_preview": ""}
    if latest:
        out["max_id"] = latest.id
        sender = db.session.get(StaffUser, latest.sender_id)
        if sender:
            out["latest_from"] = sender.full_name
            out["latest_role"] = sender.role
        if latest.audio_path:
            out["latest_preview"] = "🎤 Voice note"
        elif latest.body:
            out["latest_preview"] = (latest.body or "")[:60]
    return jsonify(**out)
