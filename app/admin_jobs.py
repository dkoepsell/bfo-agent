"""Admin control of feed jobs: see what is running, pause, stop, delete.

Served under the same Caddy basic-auth as the rest of the site (the app has
no separate admin role), and used by ``client/admin.html``.

Safety rules, each enforced server-side:

* **Pause** marks the job paused and returns at once. The runner checks the
  status between claims, so the claim already in flight finishes (its commit
  or rollback is never cut in half) and then the runner exits.
* **Stop** is a pause that waits until the runner thread has actually
  exited, so on success nothing is touching the job or its ontology.
* **Delete** is refused while a runner thread is alive (stop it first) and
  never unlinks: the job file moves to ``jobs/_trash/`` and can be restored.
  Committed axioms in the ontology are not touched by any of these.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from . import job_runner
from . import jobs as jobs_store


class JobBusy(RuntimeError):
    """The job's runner thread is alive; the operation would race it."""


def _trash_dir() -> Path:
    d = jobs_store.JOBS_DIR / "_trash"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _age_seconds(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        t = datetime.fromisoformat(iso)
        return int((datetime.now(timezone.utc) - t).total_seconds())
    except Exception:
        return None


def overview() -> dict:
    """Every job with its stored status, counts, and live runner state."""
    alive = set(job_runner.running_job_ids())
    rows = []
    for summ in jobs_store.list_jobs():
        jid = summ["job_id"]
        runner = job_runner.status(jid) or {}
        running = jid in alive
        status = summ.get("status")
        if running and status != "feeding":
            state = "stopping"            # paused, in-flight claim finishing
        elif running:
            state = "running"
        elif status == "feeding":
            state = "orphaned"            # marked feeding, no runner thread
        else:
            state = status or "unknown"
        rows.append({
            "job_id": jid,
            "name": summ.get("name"),
            "ontology": summ.get("ontology") or summ.get("ontology_name"),
            "status": status,
            "state": state,
            "running": running,
            "counts": summ.get("counts"),
            "updated_at": summ.get("updated_at"),
            "current_claim": runner.get("current_claim") if running else None,
            "last_activity_age_s": _age_seconds(runner.get("last_activity_at")) if running else None,
            "processed_this_run": runner.get("processed"),
            "avg_seconds_per_claim": runner.get("avg_seconds_per_claim"),
            "last_error": runner.get("last_error"),
        })
    order = {"running": 0, "stopping": 1, "orphaned": 2}
    rows.sort(key=lambda r: (order.get(r["state"], 3), r.get("updated_at") or ""), reverse=False)
    running_first = [r for r in rows if r["state"] in order]
    rest = sorted((r for r in rows if r["state"] not in order),
                  key=lambda r: r.get("updated_at") or "", reverse=True)
    return {"jobs": running_first + rest, "running": sorted(alive), "trash": trash_list()}


def pause(job_id: str) -> dict:
    jobs_store.set_job_status(job_id, "paused")
    return {"job_id": job_id, "paused": True,
            "running": job_id in job_runner.running_job_ids()}


def stop(job_id: str, wait_seconds: float = 30.0) -> dict:
    """Pause, then wait up to ``wait_seconds`` for the runner to exit.
    ``stopped`` is True only when no runner thread is alive for the job."""
    pause(job_id)
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while job_id in job_runner.running_job_ids() and time.monotonic() < deadline:
        time.sleep(0.5)
    running = job_id in job_runner.running_job_ids()
    out = {"job_id": job_id, "stopped": not running, "running": running}
    if running:
        cur = (job_runner.status(job_id) or {}).get("current_claim")
        out["detail"] = ("paused; the claim in flight is still finishing"
                         + (f" ({cur})" if cur else "") + ". It stops after that claim.")
    return out


def delete(job_id: str) -> dict:
    """Move the job file to the trash. Refused while its runner is alive."""
    if job_id in job_runner.running_job_ids():
        raise JobBusy(f"{job_id} is still running; stop it first")
    src = jobs_store._job_path(job_id)
    if not src.exists():
        raise FileNotFoundError(f"No job at {src}")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dst = _trash_dir() / f"{job_id}.{stamp}.json"
    with jobs_store._file_lock:
        os.replace(src, dst)
    return {"job_id": job_id, "deleted": True, "trash_file": dst.name}


def trash_list() -> list[dict]:
    out = []
    for p in sorted(_trash_dir().glob("job_*.json"), reverse=True):
        jid, _, rest = p.name.partition(".")
        name = None
        try:
            name = json.loads(p.read_text(encoding="utf-8")).get("name")
        except Exception:
            pass
        out.append({"trash_file": p.name, "job_id": jid, "name": name,
                    "deleted_at": rest.removesuffix(".json")})
    return out


def restore(trash_file: str) -> dict:
    """Move a trashed job back. Refused if a job with that id exists."""
    if "/" in trash_file or "\\" in trash_file or not trash_file.startswith("job_"):
        raise ValueError("bad trash file name")
    src = _trash_dir() / trash_file
    if not src.exists():
        raise FileNotFoundError(f"No trashed job {trash_file}")
    jid = trash_file.split(".", 1)[0]
    dst = jobs_store._job_path(jid)
    if dst.exists():
        raise JobBusy(f"{jid} already exists; not overwriting it")
    with jobs_store._file_lock:
        os.replace(src, dst)
    return {"job_id": jid, "restored": True}


def register(app) -> None:
    """Flask routes under /admin/jobs (behind the site's basic auth)."""
    from flask import jsonify, request

    def _err(e: Exception):
        code = 409 if isinstance(e, JobBusy) else 404 if isinstance(e, FileNotFoundError) \
            else 400
        return jsonify({"error": str(e)}), code

    @app.get("/admin/jobs")
    def admin_jobs():
        return jsonify(overview())

    @app.post("/admin/jobs/<job_id>/pause")
    def admin_jobs_pause(job_id):
        try:
            return jsonify(pause(job_id))
        except Exception as e:  # noqa: BLE001
            return _err(e)

    @app.post("/admin/jobs/<job_id>/stop")
    def admin_jobs_stop(job_id):
        body = request.get_json(silent=True) or {}
        try:
            wait = float(body.get("wait_seconds", 30))
            return jsonify(stop(job_id, min(max(wait, 0.0), 120.0)))
        except Exception as e:  # noqa: BLE001
            return _err(e)

    @app.post("/admin/jobs/stop_all")
    def admin_jobs_stop_all():
        ids = set(job_runner.running_job_ids()) | {
            j["job_id"] for j in jobs_store.list_jobs() if j.get("status") == "feeding"}
        for jid in ids:
            try:
                pause(jid)
            except Exception:  # noqa: BLE001
                pass
        return jsonify({"paused": sorted(ids)})

    @app.delete("/admin/jobs/<job_id>")
    def admin_jobs_delete(job_id):
        try:
            return jsonify(delete(job_id))
        except Exception as e:  # noqa: BLE001
            return _err(e)

    @app.post("/admin/jobs/trash/<trash_file>/restore")
    def admin_jobs_restore(trash_file):
        try:
            return jsonify(restore(trash_file))
        except Exception as e:  # noqa: BLE001
            return _err(e)
