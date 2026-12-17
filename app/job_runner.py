"""Server-side job feeder.

The browser used to drive feeding (one POST /feed_one per claim), so
closing the tab or logging out silently stopped the run. This module
owns the loop instead: start() spawns a daemon thread that keeps calling
the orchestrator's feed function until the job completes, is paused, or
fails repeatedly. Per-claim state is already persisted by jobs.py after
every claim, so a process restart loses nothing; the orchestrator calls
resume_incomplete() at boot to pick up any job still marked "feeding".

Progress lives in memory (status()) and is exposed by
GET /jobs/<id>/progress. On completion or failure a best-effort
plain-text POST goes to config.NOTIFY_URL if set (ntfy.sh-compatible:
body = message, "Title" header = subject).
"""

from __future__ import annotations

import logging
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from . import config
from . import jobs as jobs_store
from .storage import log_event

log = logging.getLogger(__name__)

# Stop a run (and flag the job paused) after this many claims in a row
# end in error — that pattern means the API/reasoner is down, not that
# individual claims are bad.
MAX_CONSECUTIVE_ERRORS = 5

# Installed by the orchestrator: scope_binder(job) binds this thread to the
# job's library (member or guest) and ontology (app/scope.py) for the whole
# run, including the resume-verify / on-complete / flush hooks, so a job
# never writes into whatever another user has active.
_scope_binder: Optional[Callable[[dict], object]] = None


def set_scope_binder(fn: Optional[Callable[[dict], object]]) -> None:
    global _scope_binder
    _scope_binder = fn


_runners: dict[str, dict] = {}
_threads: dict[str, threading.Thread] = {}
_registry_lock = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def start(job_id: str, feed_fn: Callable[[str, bool], dict],
          auto_accept: bool = True,
          on_complete: Callable[[str, dict], str | None] | None = None,
          resume_verify_fn: Callable[[str], bool] | None = None,
          flush_fn: Callable[[str], bool] | None = None) -> dict:
    """Start the feeder thread for a job. Idempotent: if a runner is
    already alive for this job, return its status instead of starting a
    second one.

    ``on_complete(job_id, state)`` runs best-effort after a job completes
    (not on pause/fail) -- e.g. the end-of-job FOL audit (fol-gate-spec.md
    FG-2). Whatever short string it returns is appended to the completion
    notification. It must never raise into the runner; we guard anyway.

    ``resume_verify_fn(job_id)`` (SPEC-bfo-agent-speed.md change 6) runs
    once at the top of the runner thread, before the first claim -- the
    boot-resume path passes the orchestrator's full-graph certificate here
    so a job interrupted with unverified commits is re-certified before
    feeding continues. Returning False stops the run: the job is paused
    and the failure notification fires.

    ``flush_fn(job_id)`` (SPEC-bfo-agent-speed.md change 7) runs best-effort
    when the runner exits for any reason (pause, completion, failure) so
    amortized-save mode persists its unsaved in-memory commits. It is a
    no-op unless SAVE_EVERY_COMMIT is off and unsaved commits exist.
    """
    with _registry_lock:
        t = _threads.get(job_id)
        if t is not None and t.is_alive():
            return status(job_id)
        state = {
            "job_id": job_id,
            "running": True,
            "auto_accept": auto_accept,
            "started_at": _now(),
            "last_activity_at": _now(),
            "finished_at": None,
            "outcome": None,  # completed | paused | failed
            "processed": 0,
            "committed": 0,
            # Faithful-mode claims committed as-asserted with an incoherence
            # ledger entry (fidelity-mode-spec.md FM-11 visibility).
            "flagged": 0,
            "inconsistent": 0,
            "needs_review": 0,
            "errors": 0,
            "remaining": None,
            "current_claim": None,
            "last_error": None,
            "avg_seconds_per_claim": None,
        }
        _runners[job_id] = state
        t = threading.Thread(
            target=_run, args=(job_id, feed_fn, auto_accept, state,
                               on_complete, resume_verify_fn, flush_fn),
            name=f"job-runner-{job_id}", daemon=True,
        )
        _threads[job_id] = t
        t.start()
    return status(job_id)


def running_job_ids() -> list[str]:
    """Ids of jobs whose runner thread is alive right now."""
    with _registry_lock:
        return [j for j, t in _threads.items() if t.is_alive()]


def status(job_id: str) -> dict | None:
    """Snapshot of the (current or most recent) run for this job, or
    None if no runner has been started since boot."""
    state = _runners.get(job_id)
    if state is None:
        return None
    out = dict(state)
    t = _threads.get(job_id)
    out["running"] = bool(t and t.is_alive())
    return out


def resume_incomplete(feed_fn: Callable[[str, bool], dict],
                      on_complete=None,
                      resume_verify_fn=None,
                      flush_fn=None) -> list[str]:
    """Restart runners for jobs left in status "feeding" (a run that a
    server restart or crash interrupted). Returns the resumed job ids.

    ``resume_verify_fn`` is threaded through to the runner thread so a job
    with unverified commits gets one full-graph certificate before its feed
    loop restarts (SPEC-bfo-agent-speed.md change 6)."""
    resumed = []
    for j in jobs_store.list_jobs():
        if j.get("status") == "feeding":
            start(j["job_id"], feed_fn, on_complete=on_complete,
                  resume_verify_fn=resume_verify_fn, flush_fn=flush_fn)
            resumed.append(j["job_id"])
    return resumed


def _job_working_path(job_id: str) -> Path:
    """The working.owl of the library that owns this job (jobs live in
    ``<library>/jobs/``); the active ontology for the legacy layout."""
    lib = jobs_store._job_path(job_id).parent.parent
    candidate = lib / "working.owl"
    return candidate if candidate.exists() else Path(config.WORKING_PATH)


def _fanout_hubs(working) -> list[dict]:
    """QS-D6: classes over FANOUT_LIMIT direct named subclasses (report-only)."""
    from collections import Counter
    from rdflib import Graph, RDFS, URIRef

    g = Graph()
    g.parse(str(working))
    kids = Counter(o for s, o in g.subject_objects(RDFS.subClassOf)
                   if isinstance(o, URIRef))
    limit = config.FANOUT_LIMIT
    return [{"iri": str(c), "label": str(g.value(c, RDFS.label) or ""),
             "direct_subclasses": n}
            for c, n in kids.most_common() if n > limit]


def _quality_audit_on_complete(job_id: str, flush_fn=None) -> Optional[str]:
    """QS-G2: audit the saved ontology at job completion, attach the JSON to
    the job record, and return a one-line summary for the notification.
    Evidence only; never fails the job."""
    if not getattr(config, "QUALITY_AUDIT_ON_COMPLETE", True):
        return None
    try:
        from . import quality_gates

        if flush_fn is not None:
            flush_fn(job_id)  # audit what is on disk, not a stale save
        working = _job_working_path(job_id)
        report = quality_gates.run_audit(working)
        record = {"at": _now(), **report}
        line = quality_gates.summary_line(report)
        extras = _canonical_and_profile_findings(working)
        record.update(extras)
        record["fanout_hubs"] = _fanout_hubs(working)  # QS-D6, report-only
        if extras.get("canonical_coverage"):
            gaps = extras["canonical_coverage"]["zero_coverage"]
            line += f"; canonical gaps {len(gaps)}"
        if "profile_findings" in extras:
            line += f"; profile findings {len(extras['profile_findings'])}"
        job = jobs_store.load_job(job_id)
        job["quality_audit"] = record
        jobs_store.save_job(job)
        return line
    except Exception as e:
        log.exception("quality audit failed for job %s", job_id)
        return f"quality audit failed: {e}"


def _canonical_and_profile_findings(working: Path) -> dict:
    """QS-F3 canonical coverage and QS-E1 profile findings for the job
    report. Findings only: nothing is written to the ontology or ledger
    here (the commit path owns ledgering)."""
    out: dict = {}
    manifest_path = working.parent / "manifest.json"
    if not manifest_path.exists():
        return out
    import json

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    try:
        from . import canonical

        cov = canonical.library_coverage(working, manifest)
        if cov is not None:
            out["canonical_coverage"] = cov
    except Exception as e:
        out["canonical_coverage_error"] = str(e)
    if manifest.get("profiles"):
        try:
            from rdflib import Graph
            from . import profiles

            g = Graph(); g.parse(str(working))
            out["profile_findings"] = profiles.check_profiles(g, manifest)
        except Exception as e:
            out["profile_findings_error"] = str(e)
    return out


def _run(job_id: str, feed_fn, auto_accept: bool, state: dict,
         on_complete=None, resume_verify_fn=None, flush_fn=None) -> None:
    session_id = None
    job_name = job_id
    consecutive_errors = 0
    scope_tokens = None
    t0 = time.monotonic()
    try:
        job = jobs_store.load_job(job_id)
        session_id = job.get("session_id")
        job_name = job.get("name") or job_id
        if _scope_binder is not None:
            # Binding lasts the run; undone in the finally below.
            scope_tokens = _scope_binder(job)
        log_event(session_id, "feed_run_start",
                  {"job_id": job_id, "auto_accept": auto_accept})
        _start_stall_monitor(job_id, job_name, session_id, state)

        if resume_verify_fn is not None:
            # Boot-resume certificate (SPEC-bfo-agent-speed.md change 6):
            # runs in this thread so it never blocks server boot. The
            # callback logs its own "resume_verify" event and decides the
            # curated/faithful policy; False = do not resume.
            try:
                verified = resume_verify_fn(job_id)
            except Exception as e:  # fail open; the final pass backstops
                state["last_error"] = str(e)
                verified = True
            if not verified:
                _fail(job_id, job_name, state,
                      "resume verification failed: the persisted ontology "
                      "did not pass the full-graph certificate (see the "
                      "resume_verify event in the session log)")
                return

        while True:
            # Reload status each iteration so POST /pause (or a status
            # change from anywhere else) stops the loop between claims.
            job = jobs_store.load_job(job_id)
            if job.get("status") != "feeding":
                state["outcome"] = "paused"
                break

            try:
                res = feed_fn(job_id, auto_accept)
            except Exception as e:
                consecutive_errors += 1
                state["errors"] += 1
                state["last_error"] = str(e)
                state["last_activity_at"] = _now()
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    _fail(job_id, job_name, state,
                          f"{consecutive_errors} consecutive errors; "
                          f"last: {e}")
                    break
                time.sleep(min(60, 5 * consecutive_errors))
                continue

            state["last_activity_at"] = _now()

            if res.get("fatal"):
                _fail(job_id, job_name, state,
                      res.get("error") or str(res.get("fatal")))
                break

            if res.get("done"):
                state["outcome"] = "completed"
                state["remaining"] = 0
                extra = ""
                if on_complete is not None:
                    try:
                        extra = on_complete(job_id, state) or ""
                    except Exception as e:  # never let the hook kill the run
                        extra = f"(post-run hook failed: {e})"
                quality = _quality_audit_on_complete(job_id, flush_fn)
                if quality:
                    extra = f"{extra}\n{quality}" if extra else quality
                flagged_note = (
                    f"flagged {state['flagged']}, " if state["flagged"] else ""
                )
                _notify(
                    f"BFO job finished: {job_name}",
                    f"All approved claims processed. "
                    f"committed {state['committed']}, "
                    f"{flagged_note}"
                    f"inconsistent {state['inconsistent']}, "
                    f"needs review {state['needs_review']}, "
                    f"errors {state['errors']} "
                    f"({state['processed']} this run)."
                    + (f"\n{extra}" if extra else ""),
                )
                break

            claim = res.get("claim") or {}
            st = claim.get("status")
            state["processed"] += 1
            if st == "committed":
                state["committed"] += 1
                if claim.get("verdict") == "flagged":
                    state["flagged"] += 1
            elif st == "inconsistent":
                state["inconsistent"] += 1
            elif st == "needs_review":
                state["needs_review"] += 1
            elif st == "error":
                state["errors"] += 1

            if st == "error" or res.get("error"):
                consecutive_errors += 1
                state["last_error"] = str(res.get("error") or "claim error")
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    _fail(job_id, job_name, state,
                          f"{consecutive_errors} consecutive claim errors; "
                          f"last: {state['last_error']}")
                    break
            else:
                consecutive_errors = 0

            state["remaining"] = res.get("remaining")
            state["current_claim"] = {
                "id": claim.get("id"),
                "status": st,
                "text": (claim.get("claim") or "")[:120],
            }
            state["avg_seconds_per_claim"] = round(
                (time.monotonic() - t0) / state["processed"], 1
            )
    except Exception as e:
        # Anything unexpected (job file unreadable, etc.): flag and stop.
        state["last_error"] = str(e)
        _fail(job_id, job_name, state, str(e))
    finally:
        if flush_fn is not None:
            # Amortized save: persist unsaved in-memory commits on any exit
            # (pause, completion, failure). Never let it kill the cleanup.
            try:
                flush_fn(job_id)
            except Exception:
                pass
        if scope_tokens is not None:
            from . import scope
            scope.unbind(scope_tokens)
        state["running"] = False
        state["finished_at"] = _now()
        if session_id:
            try:
                log_event(session_id, "feed_run_end", {
                    "job_id": job_id,
                    "outcome": state.get("outcome"),
                    "processed": state.get("processed"),
                    "committed": state.get("committed"),
                    "inconsistent": state.get("inconsistent"),
                    "needs_review": state.get("needs_review"),
                    "errors": state.get("errors"),
                    "last_error": state.get("last_error"),
                })
            except Exception:
                pass


def _fail(job_id: str, job_name: str, state: dict, reason: str) -> None:
    state["outcome"] = "failed"
    state["last_error"] = reason
    try:
        jobs_store.set_job_status(job_id, "paused")
    except Exception:
        pass
    _notify(
        f"BFO job stopped: {job_name}",
        f"Feed run stopped after {state['processed']} claims "
        f"(committed {state['committed']}). Reason: {reason}. "
        f"Job is paused; hit Resume to retry.",
    )


def _start_stall_monitor(job_id: str, job_name: str,
                         session_id: str | None, state: dict) -> None:
    """Spawn the last-resort stall backstop for this run (config-gated)."""
    if not getattr(config, "FEED_STALL_TIMEOUT_SECONDS", 0):
        return
    t = threading.Thread(
        target=_stall_monitor, args=(job_id, job_name, session_id, state),
        name=f"stall-monitor-{job_id}", daemon=True,
    )
    t.start()


def _stall_monitor(job_id: str, job_name: str,
                   session_id: str | None, state: dict) -> None:
    """Watch a live run for zero forward progress and pause+notify if it wedges.

    The per-operation guards (reasoner watchdog, LLM client timeout) bound each
    blocking call, but a kill-miss, a lock deadlock, or an unforeseen blocking
    I/O could still leave the runner thread stuck mid-claim -- and because the
    runner never reaches its ``finally``, the job sits silently "feeding"
    forever. This monitor makes that impossible: if no claim completes for
    config.FEED_STALL_TIMEOUT_SECONDS while the run is still active, it pauses
    the job and notifies, so every run reaches a visible, resumable state.

    ``state["last_activity_at"]`` advances after every claim (and starts at the
    run's launch time), so ``now - last_activity_at`` is exactly how long the
    current claim has been in flight. Fires at most once, then exits. Never
    touches a job that is no longer "feeding" (already done/paused/failed), so a
    long end-of-job audit or a legitimate resume certificate can't false-trip."""
    ceiling = config.FEED_STALL_TIMEOUT_SECONDS
    if not ceiling or ceiling <= 0:
        return
    tick = min(30.0, max(1.0, ceiling / 20.0))
    while True:
        time.sleep(tick)
        if not state.get("running"):
            return  # runner finished (completed/paused/failed) cleanly
        last = state.get("last_activity_at")
        try:
            elapsed = (datetime.now(timezone.utc)
                       - datetime.fromisoformat(last)).total_seconds()
        except Exception:
            continue
        if elapsed < ceiling:
            continue
        # No forward progress for the full ceiling. Confirm the job is still
        # meant to be feeding before intervening (guards the completion/audit
        # and resume-verify windows, where status is already non-"feeding").
        try:
            job = jobs_store.load_job(job_id)
        except Exception:
            continue
        if job.get("status") != "feeding":
            return
        cur = (state.get("current_claim") or {}).get("id")
        state["outcome"] = "stalled"
        state["last_error"] = (
            f"stall backstop: no claim completed for {elapsed:.0f}s "
            f"(>= FEED_STALL_TIMEOUT_SECONDS={ceiling:.0f}s)")
        try:
            jobs_store.set_job_status(job_id, "paused")
        except Exception:
            pass
        try:
            log_event(session_id, "feed_stall_paused", {
                "job_id": job_id, "elapsed_seconds": round(elapsed, 1),
                "current_claim": cur, "processed": state.get("processed"),
            })
        except Exception:
            pass
        _notify(
            f"BFO job stalled: {job_name}",
            f"No claim completed for {elapsed:.0f}s while the runner was still "
            f"active (last claim in flight: {cur}). The stall backstop paused "
            f"the job so it isn't stuck 'feeding' forever. Investigate the "
            f"wedged claim, then hit Resume.",
        )
        return


def _notify(title: str, message: str) -> None:
    """Best-effort push notification; never raises into the runner."""
    url = config.NOTIFY_URL
    if not url:
        return
    try:
        req = urllib.request.Request(
            url,
            data=message.encode("utf-8"),
            headers={"Title": title,
                     "Content-Type": "text/plain; charset=utf-8"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=10)
    except Exception:
        pass
