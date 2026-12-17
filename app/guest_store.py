"""Guest scratch libraries: private, key-paid, and temporary.

A guest signs in with their own Anthropic key (no password, no stored
library). Each guest gets a private OntologyRegistry rooted at
``data/guest_libs/<user_id>/library`` that no other user can see; their jobs
are tagged ``owner={"kind": "guest", "user_id": ...}``. Everything a guest
made (scratch ontologies, jobs, session logs, the encrypted key, the user
row) is purged on sign-out or after GUEST_TTL_HOURS, whichever comes first.
They download their OWL before then.
"""
from __future__ import annotations

import logging
import secrets
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select

from . import config, crypto
from . import jobs as jobs_store
from .db import session_scope
from .models import ByokKey, Usage, User

log = logging.getLogger(__name__)

GUEST_ROLE = "guest"
ENDED_ROLE = "guest_ended"   # signed out; awaiting purge

_registries: dict[int, object] = {}
_lock = threading.Lock()


def lib_root(user_id: int) -> Path:
    return config.GUEST_LIBS_DIR / str(int(user_id)) / "library"


def _expired(user: User) -> bool:
    created = user.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - created > timedelta(
        hours=config.GUEST_TTL_HOURS)


def active_guest_count() -> int:
    with session_scope() as s:
        users = s.scalars(select(User).where(User.role == GUEST_ROLE)).all()
        return sum(1 for u in users if not _expired(u))


def create_guest(api_key: str, model: str | None = None) -> int:
    """Create a guest user holding ``api_key`` (encrypted at rest)."""
    with session_scope() as s:
        u = User(email=f"guest-{secrets.token_hex(8)}@guest.invalid",
                 # Unusable hash: guests can never log in by password.
                 password_hash="!guest", role=GUEST_ROLE)
        u.byok = ByokKey(enc_key=crypto.encrypt_key(api_key),
                         key_hint=crypto.key_hint(api_key), model=model)
        s.add(u)
        s.flush()
        uid = u.id
    lib_root(uid).mkdir(parents=True, exist_ok=True)
    return uid


def registry_and_key(user_id) -> tuple[object, str]:
    """(private registry, decrypted key) for a live guest.

    Raises LookupError when the guest does not exist, signed out, or
    expired: the caller must not fall back to the shared library."""
    if user_id is None:
        raise LookupError("guest job has no owner id")
    with session_scope() as s:
        u = s.get(User, int(user_id))
        if u is None or u.role != GUEST_ROLE or _expired(u) or u.byok is None:
            raise LookupError("guest session has ended; its data is purged")
        key = crypto.decrypt_key(u.byok.enc_key)
    with _lock:
        reg = _registries.get(int(user_id))
        if reg is None:
            from .registry import OntologyRegistry
            root = lib_root(user_id)
            root.mkdir(parents=True, exist_ok=True)
            reg = OntologyRegistry(bfo_path=config.BFO_PATH,
                                   library_root=root, active_name=None,
                                   allow_empty=True)
            _registries[int(user_id)] = reg
    return reg, key


def end_session(user_id: int) -> None:
    """Sign-out: stop the guest's feeds and mark them for purge now."""
    with session_scope() as s:
        u = s.get(User, int(user_id))
        if u is not None and u.role == GUEST_ROLE:
            u.role = ENDED_ROLE
    purge(user_id)


def _guest_jobs(user_id: int) -> list[str]:
    out = []
    for j in jobs_store.list_jobs():
        o = j.get("owner") or {}
        if o.get("kind") == "guest" and o.get("user_id") == int(user_id):
            out.append(j["job_id"])
    return out


def purge(user_id: int) -> bool:
    """Delete everything the guest made. Returns False (retry later) while
    one of their feed runners is still finishing its current claim."""
    from . import admin_jobs, job_runner
    from .config import SESSIONS_DIR

    job_ids = _guest_jobs(user_id)
    running = set(job_runner.running_job_ids())
    busy = False
    for jid in job_ids:
        if jid in running:
            admin_jobs.pause(jid)
            busy = True
    if busy:
        return False

    for jid in job_ids:
        try:
            job = jobs_store.load_job(jid)
        except FileNotFoundError:
            continue
        sid = job.get("session_id")
        if sid:
            for suffix in (".jsonl", ".gate.jsonl"):
                (SESSIONS_DIR / f"{sid}{suffix}").unlink(missing_ok=True)
        (jobs_store.JOBS_DIR / f"{jid}.json").unlink(missing_ok=True)

    with _lock:
        _registries.pop(int(user_id), None)
    try:
        from .orchestrator import drop_guest_clients
        drop_guest_clients(int(user_id))
    except Exception:  # noqa: BLE001
        pass
    shutil.rmtree(config.GUEST_LIBS_DIR / str(int(user_id)), ignore_errors=True)
    with session_scope() as s:
        for row in s.scalars(select(Usage).where(Usage.user_id == int(user_id))):
            s.delete(row)
        u = s.get(User, int(user_id))
        if u is not None and u.role in (GUEST_ROLE, ENDED_ROLE):
            s.delete(u)
    log.info("purged guest %s (%d jobs)", user_id, len(job_ids))
    return True


def sweep() -> int:
    """Purge ended and expired guests. Returns how many were purged."""
    with session_scope() as s:
        users = s.scalars(select(User).where(
            User.role.in_([GUEST_ROLE, ENDED_ROLE]))).all()
        due = [u.id for u in users if u.role == ENDED_ROLE or _expired(u)]
    n = 0
    for uid in due:
        try:
            if purge(uid):
                n += 1
        except Exception as e:  # noqa: BLE001 — retry next sweep
            log.warning("guest purge %s failed: %s", uid, e)
    return n


_sweeper_started = False


def start_sweeper(interval_s: float = 600.0) -> None:
    global _sweeper_started
    if _sweeper_started:
        return
    _sweeper_started = True

    def loop():
        while True:
            try:
                sweep()
            except Exception as e:  # noqa: BLE001
                log.warning("guest sweep failed: %s", e)
            time.sleep(interval_s)

    threading.Thread(target=loop, name="guest-sweeper", daemon=True).start()
