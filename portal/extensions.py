db = None
login_manager = None
_bound = False
def bind(host_db, host_login_manager=None):
    global db, login_manager, _bound
    if host_db is None:
        raise RuntimeError("register_portal() needs the website's SQLAlchemy instance")
    db, login_manager, _bound = host_db, host_login_manager, True
    return db
def require_bound():
    if not _bound:
        raise RuntimeError("portal.models imported before register_portal(app, db, ...)")
