"""Logins: two members share the stored library; guests bring their own key.

* Members are the only password accounts. They must be listed in
  MEMBER_EMAILS and are created with scripts/manage_users.py (never via the
  web). They read and write the shared ontology library, pay with the owner
  key, and each has their own "active" ontology in their session, so two
  members can work and feed different ontologies at the same time.
* Guests sign in with an Anthropic key only. They get a private scratch
  library (app/guest_store.py) that no one else can see. It is purged on
  sign-out or after GUEST_TTL_HOURS. They never see the shared library or
  member jobs, and members' views do not list guest jobs.

``register(app)`` installs the /auth routes and a before_request gate that
binds each request's scope (app/scope.py).
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections import defaultdict, deque

from flask import g, jsonify, request, session
from flask_login import LoginManager, current_user, login_user, logout_user
from sqlalchemy import select
from werkzeug.security import check_password_hash, generate_password_hash

from . import config, guest_store, scope
from . import jobs as jobs_store
from .db import init_db, session_scope
from .models import User

log = logging.getLogger(__name__)

MEMBER_ROLES = ("member", "admin")
MIN_PASSWORD_LEN = 12

# Paths reachable without a login.
_PUBLIC = ("/health", "/auth/")
# Shared-library or operator surfaces a guest may never reach.
_GUEST_FORBIDDEN = ("/admin", "/coverage", "/extract/coverage")
_JOB_PATH = re.compile(r"^/jobs/(job_[0-9a-f]+)(?:/|$)")
_SESSION_PATH = re.compile(r"^/session/([^/]+)$")

# Brute-force brake on member login: N failures per IP per window.
_FAIL_WINDOW_S = 900
_FAIL_MAX = 8
_fails: dict[str, deque] = defaultdict(deque)
_fails_lock = threading.Lock()


# ---------------------------------------------------------------- helpers
def hash_password(pw: str) -> str:
    return generate_password_hash(pw)


def is_member_email(email: str) -> bool:
    return email.strip().lower() in config.MEMBER_EMAILS


def _client_ip() -> str:
    fwd = request.headers.get("X-Forwarded-For", "")
    return (fwd.split(",")[0].strip() if fwd else request.remote_addr) or "?"


def _throttled(ip: str) -> bool:
    now = time.monotonic()
    with _fails_lock:
        q = _fails[ip]
        while q and now - q[0] > _FAIL_WINDOW_S:
            q.popleft()
        return len(q) >= _FAIL_MAX


def _record_fail(ip: str) -> None:
    with _fails_lock:
        _fails[ip].append(time.monotonic())


def _validate_anthropic_key(key: str) -> str | None:
    """Cheap live check of a guest key. Returns an error string, or None."""
    try:
        import anthropic
        anthropic.Anthropic(api_key=key, timeout=15.0).models.list(limit=1)
    except Exception as e:  # noqa: BLE001
        name = type(e).__name__
        if "Authentication" in name or "PermissionDenied" in name:
            return "Anthropic rejected this API key"
        return f"could not verify the key with Anthropic ({name})"
    return None


def current_scope_kind() -> str | None:
    sc = scope.current()
    return sc.kind if sc else None


def owner_for_new_job() -> dict | None:
    """Owner stamp for a job created by the current caller."""
    sc = scope.current()
    if sc is None:
        return None
    return {"kind": sc.kind, "user_id": sc.user_id}


def job_visible(job: dict) -> bool:
    """Members see member (and legacy, unowned) jobs; a guest sees only
    their own. With no scope bound (auth off / CLI) everything is visible."""
    sc = scope.current()
    if sc is None:
        return True
    owner = job.get("owner") or {}
    if sc.kind == scope.GUEST:
        return owner.get("kind") == scope.GUEST and owner.get("user_id") == sc.user_id
    return owner.get("kind") != scope.GUEST


def _unauthorized(msg="sign in required"):
    return jsonify({"error": msg, "auth_required": True}), 401


# ---------------------------------------------------------------- gate
def _gate():
    path = request.path
    if request.method == "OPTIONS" or path == "/" or path.startswith("/static/"):
        return None
    if any(path == p.rstrip("/") or path.startswith(p) for p in _PUBLIC):
        return None

    authed = current_user.is_authenticated
    if not authed:
        if config.AUTH_REQUIRED:
            return _unauthorized()
        return None  # legacy open mode (tests / local dev): no scope bound

    role = current_user.role
    active = session.get("active_ontology")
    if role in MEMBER_ROLES:
        if not is_member_email(current_user.email):
            logout_user()
            return _unauthorized("this account is no longer a member")
        g._scope_tokens = scope.bind(
            scope.Scope(scope.MEMBER, current_user.id), active)
    elif role == guest_store.GUEST_ROLE:
        if any(path == p or path.startswith(p + "/") for p in _GUEST_FORBIDDEN):
            return jsonify({"error": "not available to guests"}), 403
        try:
            reg, key = guest_store.registry_and_key(current_user.id)
        except LookupError as e:
            logout_user()
            return _unauthorized(str(e))
        g._scope_tokens = scope.bind(
            scope.Scope(scope.GUEST, current_user.id, reg, key), active)
    else:
        logout_user()
        return _unauthorized()

    # Per-job access: a job you cannot see does not exist for you.
    m = _JOB_PATH.match(path)
    if m:
        try:
            job = jobs_store.load_job(m.group(1))
        except (FileNotFoundError, ValueError):
            job = None
        if job is not None and not job_visible(job):
            return jsonify({"error": f"No job {m.group(1)}"}), 404
    m = _SESSION_PATH.match(path)
    if m and scope.is_guest():
        sid = m.group(1)
        mine = any(j.get("session_id") == sid for j in jobs_store.list_jobs()
                   if job_visible(j))
        if not mine:
            return jsonify({"error": "not found"}), 404
    return None


def _teardown(_exc=None):
    tokens = g.pop("_scope_tokens", None)
    if tokens is not None:
        scope.unbind(tokens)


# ---------------------------------------------------------------- routes
def register(app) -> None:
    init_db()
    app.secret_key = config.SECRET_KEY
    if config.AUTH_REQUIRED and config.SECRET_KEY in ("", "dev-insecure-change-me"):
        log.warning("AUTH_REQUIRED with the default SECRET_KEY: set SECRET_KEY "
                    "in .env or sessions can be forged")
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=config.SESSION_COOKIE_SECURE,
        REMEMBER_COOKIE_SECURE=config.SESSION_COOKIE_SECURE,
    )

    lm = LoginManager()
    lm.init_app(app)

    @lm.user_loader
    def _load(uid):
        with session_scope() as s:
            u = s.get(User, int(uid))
            if u is not None:
                _ = u.byok  # load before the session closes
            return u

    @lm.unauthorized_handler
    def _unauth():
        return _unauthorized()

    app.before_request(_gate)
    app.teardown_request(_teardown)
    if config.AUTH_REQUIRED:
        guest_store.start_sweeper()

    @app.get("/auth/me")
    def auth_me():
        if not current_user.is_authenticated:
            return jsonify({"authenticated": False,
                            "auth_required": config.AUTH_REQUIRED})
        kind = "member" if current_user.role in MEMBER_ROLES else "guest"
        out = {"authenticated": True, "kind": kind,
               "active_ontology": session.get("active_ontology")}
        if kind == "member":
            out["email"] = current_user.email
        else:
            out["key_hint"] = current_user.byok.key_hint if current_user.byok else None
            out["expires_hours"] = config.GUEST_TTL_HOURS
        return jsonify(out)

    @app.post("/auth/login")
    def auth_login():
        ip = _client_ip()
        if _throttled(ip):
            return jsonify({"error": "too many failed sign-ins; try again later"}), 429
        body = request.get_json(silent=True) or {}
        email = (body.get("email") or "").strip().lower()
        pw = body.get("password") or ""
        user = None
        if email and pw and is_member_email(email):
            with session_scope() as s:
                user = s.scalars(select(User).where(User.email == email)).first()
                if user is not None:
                    _ = user.byok
        if (user is None or user.role not in MEMBER_ROLES
                or not check_password_hash(user.password_hash, pw)):
            _record_fail(ip)
            return jsonify({"error": "wrong email or password"}), 401
        session.clear()
        login_user(user)
        return jsonify({"authenticated": True, "kind": "member", "email": user.email})

    @app.post("/auth/guest")
    def auth_guest():
        ip = _client_ip()
        if _throttled(ip):
            return jsonify({"error": "too many failed attempts; try again later"}), 429
        body = request.get_json(silent=True) or {}
        key = (body.get("api_key") or "").strip()
        if not re.fullmatch(r"sk-ant-[A-Za-z0-9_\-]{20,200}", key):
            return jsonify({"error": "enter an Anthropic API key (sk-ant-...)"}), 400
        if guest_store.active_guest_count() >= config.GUEST_MAX_ACTIVE:
            return jsonify({"error": "guest capacity is full right now; try later"}), 503
        err = _validate_anthropic_key(key)
        if err:
            _record_fail(ip)
            return jsonify({"error": err}), 400
        uid = guest_store.create_guest(key)
        with session_scope() as s:
            user = s.get(User, uid)
            _ = user.byok
        session.clear()
        login_user(user)
        return jsonify({"authenticated": True, "kind": "guest",
                        "expires_hours": config.GUEST_TTL_HOURS})

    @app.post("/auth/logout")
    def auth_logout():
        if current_user.is_authenticated and current_user.role == guest_store.GUEST_ROLE:
            uid = current_user.id
            logout_user()
            session.clear()
            guest_store.end_session(uid)
            return jsonify({"authenticated": False, "guest_data_deleted": True})
        logout_user()
        session.clear()
        return jsonify({"authenticated": False})

    @app.post("/auth/password")
    def auth_password():
        if not current_user.is_authenticated or current_user.role not in MEMBER_ROLES:
            return _unauthorized()
        body = request.get_json(silent=True) or {}
        old, new = body.get("old_password") or "", body.get("new_password") or ""
        if len(new) < MIN_PASSWORD_LEN:
            return jsonify({"error": f"new password must be at least {MIN_PASSWORD_LEN} characters"}), 400
        with session_scope() as s:
            u = s.get(User, current_user.id)
            if u is None or not check_password_hash(u.password_hash, old):
                return jsonify({"error": "current password is wrong"}), 401
            u.password_hash = hash_password(new)
        return jsonify({"changed": True})
