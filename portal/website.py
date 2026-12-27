"""
Website-management area (separate from the clinic portal).

Reached by the "Website Admin" login on the LEFT of the public homepage.
Uses the existing portal ADMIN accounts. Lets the admin:
  - read messages visitors send through the homepage contact form, and reply
    (reply is saved AND emailed to the visitor when they left an email)
  - post daily updates that show on the public website

This is mounted by the HOST site (not under /portal) at /site-admin.
"""
import re
from functools import wraps
from datetime import datetime

from flask import (Blueprint, render_template, request, redirect, url_for,
                   flash, session, abort)
from flask_login import login_user, logout_user, current_user

from .extensions import db
from .models import StaffUser, ContactMessage, SitePost
from .utils import audit

bp = Blueprint("website_admin", __name__, template_folder="templates")

EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def _is_site_admin():
    return (current_user.is_authenticated
            and isinstance(current_user._get_current_object(), StaffUser)
            and current_user.role == "admin")


def site_admin_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not _is_site_admin():
            return redirect(url_for("home"))
        return fn(*a, **kw)
    return wrapper


# ─────────────────────────── auth ───────────────────────────
@bp.route("/login", methods=["POST"])
def login():
    """Website-admin login (from the left-side panel). Portal admin only."""
    username = (request.form.get("username") or "").strip()
    password = (request.form.get("password") or "").strip()
    user = StaffUser.query.filter_by(username=username).first()
    if user and user.active and user.role == "admin" and user.check_password(password):
        login_user(user, remember=False)
        audit("WEBSITE_ADMIN_LOGIN", f"user={user.username}", user_id=user.id)
        return redirect(url_for("website_admin.inbox"))
    flash("Only the clinic admin can manage the website. Check the username and password.",
          "danger")
    return redirect(url_for("home"))


@bp.route("/logout")
def logout():
    logout_user()
    return redirect(url_for("home"))


# ─────────────────────── dashboard / inbox ───────────────────────
@bp.route("/")
@site_admin_required
def dashboard():
    return redirect(url_for("website_admin.inbox"))


@bp.route("/messages")
@site_admin_required
def inbox():
    show = request.args.get("show", "all")
    q = ContactMessage.query
    if show == "unread":
        q = q.filter_by(is_read=False)
    elif show == "unanswered":
        q = q.filter(ContactMessage.replied_at.is_(None))
    msgs = q.order_by(ContactMessage.created_at.desc()).all()
    unread = ContactMessage.query.filter_by(is_read=False).count()
    unanswered = ContactMessage.query.filter(ContactMessage.replied_at.is_(None)).count()
    return render_template("portal/website/inbox.html", msgs=msgs, show=show,
                           unread=unread, unanswered=unanswered)


@bp.route("/messages/<int:mid>")
@site_admin_required
def message_view(mid):
    m = db.session.get(ContactMessage, mid) or abort(404)
    if not m.is_read:
        m.is_read = True
        db.session.commit()
    return render_template("portal/website/message.html", m=m)


@bp.route("/messages/<int:mid>/reply", methods=["POST"])
@site_admin_required
def message_reply(mid):
    from . import mailer
    m = db.session.get(ContactMessage, mid) or abort(404)
    reply = (request.form.get("reply") or "").strip()
    if not reply:
        flash("Write a reply first.", "warning")
        return redirect(url_for("website_admin.message_view", mid=mid))

    m.reply_body = reply
    m.replied_at = datetime.utcnow()
    m.replied_by = current_user.id
    m.is_read = True

    # Try to email the reply if we have an address and SMTP is set up.
    emailed = False
    to_addr = m.email or (m.contact if m.contact and EMAIL_RE.fullmatch(m.contact.strip()) else None)
    if to_addr and mailer.smtp_configured():
        try:
            from flask import current_app
            clinic = current_app.config.get("PORTAL_CLINIC_NAME", "AJOSE Herbal Care")
            mailer.send_email(
                to_addr, f"Re: your message to {clinic}",
                f"Hello {m.name},\n\n{reply}\n\n— {clinic}",
                f"<p>Hello {m.name},</p><p>{reply}</p><p style='color:#999'>— {clinic}</p>")
            emailed = True
        except Exception as e:
            print(f"[WEBSITE REPLY] email failed for msg {mid}: {e}")
    m.reply_emailed = emailed
    db.session.commit()
    audit("WEBSITE_REPLY", f"msg={mid} emailed={emailed}")
    if emailed:
        flash("Reply saved and emailed to the visitor.", "success")
    elif to_addr:
        flash("Reply saved. Email could not be sent (check email setup) — "
              "reach the visitor by phone.", "warning")
    else:
        flash("Reply saved. No email on file — reach the visitor via the "
              "phone/contact they left.", "info")
    return redirect(url_for("website_admin.message_view", mid=mid))


@bp.route("/messages/<int:mid>/delete", methods=["POST"])
@site_admin_required
def message_delete(mid):
    m = db.session.get(ContactMessage, mid) or abort(404)
    db.session.delete(m); db.session.commit()
    audit("WEBSITE_MSG_DELETE", f"msg={mid}")
    flash("Message deleted.", "info")
    return redirect(url_for("website_admin.inbox"))


# ─────────────────────── daily posts ───────────────────────
@bp.route("/posts")
@site_admin_required
def posts():
    all_posts = SitePost.query.order_by(SitePost.created_at.desc()).all()
    return render_template("portal/website/posts.html", posts=all_posts)


@bp.route("/posts/new", methods=["GET", "POST"])
@site_admin_required
def post_new():
    if request.method == "POST":
        title = (request.form.get("title") or "").strip()
        body  = (request.form.get("body") or "").strip()
        if not title or not body:
            flash("A post needs a title and some text.", "warning")
            return redirect(url_for("website_admin.post_new"))
        p = SitePost(title=title, body=body, author_id=current_user.id,
                     author_name=current_user.full_name,
                     published=(request.form.get("published") == "yes"))
        db.session.add(p); db.session.commit()
        audit("WEBSITE_POST_NEW", f"post={p.id}")
        flash("Post published." if p.published else "Post saved as draft.", "success")
        return redirect(url_for("website_admin.posts"))
    return render_template("portal/website/post_form.html", post=None)


@bp.route("/posts/<int:pid>/edit", methods=["GET", "POST"])
@site_admin_required
def post_edit(pid):
    p = db.session.get(SitePost, pid) or abort(404)
    if request.method == "POST":
        p.title = (request.form.get("title") or "").strip()
        p.body  = (request.form.get("body") or "").strip()
        p.published = (request.form.get("published") == "yes")
        db.session.commit()
        audit("WEBSITE_POST_EDIT", f"post={pid}")
        flash("Post updated.", "success")
        return redirect(url_for("website_admin.posts"))
    return render_template("portal/website/post_form.html", post=p)


@bp.route("/posts/<int:pid>/delete", methods=["POST"])
@site_admin_required
def post_delete(pid):
    p = db.session.get(SitePost, pid) or abort(404)
    db.session.delete(p); db.session.commit()
    audit("WEBSITE_POST_DELETE", f"post={pid}")
    flash("Post deleted.", "info")
    return redirect(url_for("website_admin.posts"))
