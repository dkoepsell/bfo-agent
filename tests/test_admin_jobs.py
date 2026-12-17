"""Admin job control (app/admin_jobs.py): list, pause, stop, safe delete,
restore."""
from __future__ import annotations

import threading

import pytest

from app import admin_jobs, job_runner
from app import jobs as jobs_store


@pytest.fixture()
def jobs_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs_store, "JOBS_DIR", tmp_path)
    return tmp_path


def _job(name="t"):
    job = jobs_store.create_job(name)
    return job["job_id"]


@pytest.fixture()
def fake_runner(monkeypatch):
    """A runner thread that runs until its job leaves 'feeding'."""
    started: dict[str, threading.Thread] = {}

    def run(job_id, gate):
        gate.wait(5)
        while jobs_store.load_job(job_id)["status"] == "feeding":
            threading.Event().wait(0.05)

    def start(job_id, gate):
        jobs_store.set_job_status(job_id, "feeding")
        t = threading.Thread(target=run, args=(job_id, gate), daemon=True)
        t.start()
        started[job_id] = t
    monkeypatch.setattr(job_runner, "running_job_ids",
                        lambda: [j for j, t in started.items() if t.is_alive()])
    monkeypatch.setattr(job_runner, "status", lambda j: {"current_claim": "c1"} if j in started else None)
    return start


def test_overview_marks_running_and_orphaned(jobs_dir, fake_runner):
    a, b, c = _job("a"), _job("b"), _job("c")
    gate = threading.Event()
    fake_runner(a, gate)
    jobs_store.set_job_status(b, "feeding")        # no thread: orphaned
    states = {j["job_id"]: j["state"] for j in admin_jobs.overview()["jobs"]}
    assert states[a] == "running" and states[b] == "orphaned"
    assert admin_jobs.overview()["jobs"][0]["job_id"] == a
    gate.set()
    admin_jobs.stop(a, 5)


def test_delete_refused_while_running_then_allowed_after_stop(jobs_dir, fake_runner):
    jid = _job()
    gate = threading.Event()
    fake_runner(jid, gate)
    with pytest.raises(admin_jobs.JobBusy):
        admin_jobs.delete(jid)
    gate.set()
    out = admin_jobs.stop(jid, wait_seconds=5)
    assert out["stopped"] is True
    res = admin_jobs.delete(jid)
    assert res["deleted"] and not jobs_store._job_path(jid).exists()
    assert [t["job_id"] for t in admin_jobs.trash_list()] == [jid]


def test_stop_reports_when_claim_still_in_flight(jobs_dir, fake_runner, monkeypatch):
    jid = _job()
    gate = threading.Event()                       # never set during stop
    fake_runner(jid, gate)
    out = admin_jobs.stop(jid, wait_seconds=0.2)
    assert out["stopped"] is False and "still finishing" in out["detail"]
    assert jobs_store.load_job(jid)["status"] == "paused"
    gate.set()


def test_restore_and_no_overwrite(jobs_dir, fake_runner):
    jid = _job()
    name = admin_jobs.delete(jid)["trash_file"]
    assert admin_jobs.restore(name)["restored"]
    assert jobs_store._job_path(jid).exists()
    name2 = admin_jobs.delete(jid)["trash_file"]
    jobs_store._job_path(jid).write_text(jobs_store._job_path(jid).with_suffix("").name)  # recreate
    with pytest.raises(admin_jobs.JobBusy):
        admin_jobs.restore(name2)
    with pytest.raises(ValueError):
        admin_jobs.restore("../etc/passwd")


def test_http_routes(jobs_dir, fake_runner):
    from flask import Flask
    app = Flask(__name__)
    admin_jobs.register(app)
    c = app.test_client()
    jid = _job()
    gate = threading.Event()
    fake_runner(jid, gate)
    assert c.get("/admin/jobs").get_json()["running"] == [jid]
    assert c.delete(f"/admin/jobs/{jid}").status_code == 409
    assert c.post("/admin/jobs/stop_all").get_json()["paused"] == [jid]
    gate.set()
    assert c.post(f"/admin/jobs/{jid}/stop", json={"wait_seconds": 5}).get_json()["stopped"]
    assert c.delete(f"/admin/jobs/{jid}").status_code == 200
    assert c.delete("/admin/jobs/job_missing").status_code == 404
