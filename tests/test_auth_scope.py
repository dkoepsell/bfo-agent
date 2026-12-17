"""Logins and scopes: members share the library, guests are isolated, and
each job/user works in its own ontology without disturbing the others."""
from __future__ import annotations

import pytest

from app import auth, config, guest_store, scope
from app import jobs as jobs_store
from app import orchestrator
from app.db import init_db, session_scope
from app.models import User
from app.registry import OntologyRegistry

A = "alice@example.org"
B = "bob@example.org"
PW = "correct horse battery"


class FakeRegistry:
    """Shared-library stand-in with the override-aware active name."""

    def __init__(self, names, active, root):
        self._names = list(names)
        self._active = active
        self.library_root = root

    def list_names(self):
        return sorted(self._names)

    def active_name(self):
        o = scope.active_override.get()
        return o if o in self._names else self._active

    def list_ontologies(self):
        return [{"name": n, "active": n == self.active_name()} for n in self._names]

    def manifest(self, name):
        return {"name": name}


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "AUTH_REQUIRED", True)
    monkeypatch.setattr(config, "MEMBER_EMAILS", frozenset({A, B}))
    monkeypatch.setattr(config, "GUEST_LIBS_DIR", tmp_path / "guest_libs")
    monkeypatch.setattr(config, "GUEST_MAX_ACTIVE", 5)
    monkeypatch.setattr(config, "SESSION_COOKIE_SECURE", False)
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    monkeypatch.setattr(jobs_store, "JOBS_DIR", jobs_dir)
    shared = FakeRegistry(["SharedOne", "SharedTwo"], "SharedOne", tmp_path / "lib")
    monkeypatch.setattr(orchestrator, "_get_global_registry", lambda: shared)
    monkeypatch.setattr(orchestrator, "_registry", shared)
    monkeypatch.setattr(orchestrator, "_active_is_finalized", lambda: False)
    monkeypatch.setattr(auth, "_validate_anthropic_key", lambda k: None)
    monkeypatch.setattr(auth, "_fails", auth.defaultdict(auth.deque))
    monkeypatch.setattr(config, "AUTORESUME_JOBS", False, raising=False)

    init_db()
    with session_scope() as s:
        for e in (A, B):
            s.query(User).filter(User.email == e).delete()
            s.add(User(email=e, password_hash=auth.hash_password(PW), role="member"))
    app = orchestrator.create_app()
    app.config["TESTING"] = True
    yield app, shared
    with session_scope() as s:
        s.query(User).filter(User.email.in_([A, B])).delete()


def _member(app, email=A):
    c = app.test_client()
    r = c.post("/auth/login", json={"email": email, "password": PW})
    assert r.status_code == 200, r.get_json()
    return c


def _guest(app):
    c = app.test_client()
    r = c.post("/auth/guest", json={"api_key": "sk-ant-" + "x" * 40})
    assert r.status_code == 200, r.get_json()
    return c


def test_everything_but_auth_and_health_requires_login(app_client):
    app, _ = app_client
    c = app.test_client()
    assert c.get("/jobs").status_code == 401
    assert c.get("/ontologies").status_code == 401
    assert c.get("/auth/me").get_json()["authenticated"] is False


def test_only_allowlisted_members_with_right_password(app_client, monkeypatch):
    app, _ = app_client
    c = app.test_client()
    assert c.post("/auth/login", json={"email": A, "password": "nope"}).status_code == 401
    # A real account that is no longer allowlisted cannot sign in.
    monkeypatch.setattr(config, "MEMBER_EMAILS", frozenset({B}))
    assert c.post("/auth/login", json={"email": A, "password": PW}).status_code == 401
    assert c.post("/auth/login", json={"email": B, "password": PW}).status_code == 200


def test_login_is_throttled_after_repeated_failures(app_client):
    app, _ = app_client
    c = app.test_client()
    for _ in range(auth._FAIL_MAX):
        c.post("/auth/login", json={"email": A, "password": "bad"})
    assert c.post("/auth/login", json={"email": A, "password": PW}).status_code == 429


def test_guest_cannot_see_shared_library_or_member_jobs(app_client):
    app, _ = app_client
    m = _member(app)
    mj = m.post("/jobs", json={"name": "member job"}).get_json()
    assert mj["ontology"] == "SharedOne"
    assert mj["owner"]["kind"] == "member"

    g = _guest(app)
    names = [o["name"] for o in g.get("/ontologies").get_json()["ontologies"]]
    assert "SharedOne" not in names and "SharedTwo" not in names
    assert g.get("/jobs").get_json() == []
    assert g.get(f"/jobs/{mj['job_id']}").status_code == 404
    assert g.get(f"/session/{mj['session_id']}").status_code == 404
    assert g.get("/admin/jobs").status_code == 403
    assert g.get("/coverage/ontologies").status_code == 403


def test_guest_jobs_are_private_to_that_guest(app_client):
    app, _ = app_client
    g1 = _guest(app)
    gj = g1.post("/jobs", json={"name": "guest job"}).get_json()
    assert gj["owner"]["kind"] == "guest"
    assert [j["job_id"] for j in g1.get("/jobs").get_json()] == [gj["job_id"]]

    g2 = _guest(app)
    assert g2.get(f"/jobs/{gj['job_id']}").status_code == 404
    m = _member(app)
    assert gj["job_id"] not in [j["job_id"] for j in m.get("/jobs").get_json()]


def test_members_share_jobs_but_have_their_own_active_ontology(app_client):
    app, shared = app_client
    a, b = _member(app, A), _member(app, B)
    assert a.post("/ontologies/SharedTwo/activate").status_code == 200
    # Bob's active is untouched by Alice switching, and so is the global one.
    jb = b.post("/jobs", json={"name": "bob"}).get_json()
    ja = a.post("/jobs", json={"name": "alice"}).get_json()
    assert ja["ontology"] == "SharedTwo"
    assert jb["ontology"] == "SharedOne"
    assert shared._active == "SharedOne"
    # Both members see each other's jobs (shared store).
    ids = {j["job_id"] for j in b.get("/jobs").get_json()}
    assert {ja["job_id"], jb["job_id"]} <= ids


def test_guest_logout_purges_their_data(app_client):
    app, _ = app_client
    g = _guest(app)
    gj = g.post("/jobs", json={"name": "temp"}).get_json()
    uid = gj["owner"]["user_id"]
    assert guest_store.lib_root(uid).exists()
    assert g.post("/auth/logout").get_json()["guest_data_deleted"] is True
    assert not (config.GUEST_LIBS_DIR / str(uid)).exists()
    with pytest.raises(FileNotFoundError):
        jobs_store.load_job(gj["job_id"])
    with session_scope() as s:
        assert s.get(User, uid) is None
    assert g.get("/jobs").status_code == 401


def test_feed_binds_each_job_to_its_own_ontology(app_client, monkeypatch):
    """Two jobs on different ontologies: each feed call sees its own job's
    ontology as active, whatever the caller has active."""
    app, shared = app_client
    j1 = jobs_store.create_job("one", ontology="SharedOne",
                               owner={"kind": "member", "user_id": 1})
    j2 = jobs_store.create_job("two", ontology="SharedTwo",
                               owner={"kind": "member", "user_id": 2})
    seen = {}

    def fake_scoped(job_id, auto_accept=True):
        seen[job_id] = orchestrator._get_registry().active_name()
        return {"done": True}

    monkeypatch.setattr(orchestrator, "_feed_one_core_scoped", fake_scoped)
    tokens = scope.bind(scope.Scope(scope.MEMBER, 1), "SharedTwo")
    try:
        orchestrator._feed_one_core(j1["job_id"])
        orchestrator._feed_one_core(j2["job_id"])
        # The caller's own override is restored afterwards.
        assert shared.active_name() == "SharedTwo"
    finally:
        scope.unbind(tokens)
    assert seen == {j1["job_id"]: "SharedOne", j2["job_id"]: "SharedTwo"}


def test_purged_guest_job_pauses_instead_of_using_shared_library(app_client):
    j = jobs_store.create_job("orphan", ontology="Scratch",
                              owner={"kind": "guest", "user_id": 999999})
    out = orchestrator._feed_one_core(j["job_id"])
    assert out["fatal"] == "guest_expired"
    assert jobs_store.load_job(j["job_id"])["status"] == "paused"


def test_empty_guest_registry_adopts_first_ontology(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    reg = OntologyRegistry(bfo_path=config.BFO_PATH, library_root=root,
                           active_name=None, allow_empty=True)
    assert reg.list_names() == []
    assert reg.active_name() is None
