"""Flask orchestrator.

Endpoints:
  POST /propose       utterance -> structured proposal + reasoner verdict
  POST /commit        confirmed proposal -> write to working ontology + git
  GET  /graph         current ontology stats + recent commits
  GET  /graph/classes list working classes with parents
  GET  /graph/individuals  list named individuals with types
  POST /query         grounded Q&A against the working ontology
  GET  /session/<id>  replay the event log
  GET  /health        liveness
"""
from __future__ import annotations

import atexit
import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

log = logging.getLogger(__name__)

from flask import Flask, Response, jsonify, request
from flask_cors import CORS
from pydantic import ValidationError

from . import config
from . import coherence_gate as gate_mod
from . import gate_client
from . import incoherence_ledger as ledger_mod
from . import kext as kext_mod
from . import job_health
from . import job_runner
from . import job_transfer
from . import jobs as jobs_store
from . import timing
from . import scope
from .coherence_gate import GateOutcome, GatePolicy
from .extractor import ClaimExtractor, chunk_text
from .llm_proposer import LLMProposer
from .ontology_manager import CommitCoherenceError, OntologyManager
from .registry import FinalizeVerificationError, OntologyNotFoundError, OntologyRegistry
from .schema import (
    CommitRequest,
    Proposal,
    ProposeRequest,
    QueryRequest,
    QueryResponse,
)
from .storage import (
    gate_log_path,
    git_commit_library_change,
    git_commit_working_ontology,
    load_session,
    log_event,
    log_gate_events,
    recent_commits,
    session_path,
)


# Global single-instance state. The orchestrator is not designed for
# concurrent writers; a single lock serializes proposal/commit operations.
_lock = threading.Lock()
_registry: OntologyRegistry | None = None
# Guards the one-time registry build. Without it, every request that arrives
# while the first build is still loading the library (e.g. live-UML event
# streams reconnecting the moment the server restarts) starts its own full
# load of every ontology, and the copies pile up until the box runs out of
# memory.
_registry_init_lock = threading.Lock()
_proposer: LLMProposer | None = None
_extractor: ClaimExtractor | None = None
_norm_extractor = None   # chainlab.NormExtractor, lazily built
# Small in-memory store of the latest proposal per id so /commit can round-trip
_proposal_cache: dict[str, Proposal] = {}


def _get_global_registry() -> OntologyRegistry:
    global _registry
    if _registry is not None:
        return _registry
    with _registry_init_lock:
        if _registry is None:
            active = config.active_ontology_name()
            if active is None:
                raise RuntimeError(
                    "No active ontology name in config. Did phase 1 run?"
                )
            _registry = OntologyRegistry(
                bfo_path=config.BFO_PATH,
                library_root=config.LIBRARY_ROOT,
                active_name=active,
            )
    return _registry


def _get_registry() -> OntologyRegistry:
    """The registry for the current caller (app/scope.py): a guest's private
    scratch library when a guest scope is bound, else the shared library."""
    sc = scope.current()
    if sc is not None and sc.registry is not None:
        return sc.registry
    return _get_global_registry()


def _library_root() -> Path:
    """Library directory of the current caller: a guest's scratch library,
    else the shared library (unchanged pre-login behaviour)."""
    sc = scope.current()
    if sc is not None and sc.registry is not None:
        return sc.registry.library_root
    return config.LIBRARY_ROOT


def _scoped_git_commit(paths, message: str) -> None:
    """Git-track library changes for the shared library only; a guest's
    scratch library is throwaway and lives outside the repo."""
    if scope.is_guest():
        return
    git_commit_library_change(paths, message)


def _get_manager() -> OntologyManager:
    """Backward-compatible shortcut to the active manager.

    Preserves the method name used throughout this module so the phase 2
    diff stays minimal. Phase 3 will add a dispatcher that honors an
    optional ontology-name parameter.
    """
    return _get_registry().active_manager()


# Guests pay with their own key: one client set per guest user, built on
# first use and dropped when the guest is purged (app/auth.py).
_guest_clients: dict[int, dict] = {}
_guest_clients_lock = threading.Lock()


def _guest_client(kind: str, factory):
    sc = scope.current()
    with _guest_clients_lock:
        bucket = _guest_clients.setdefault(sc.user_id, {})
        if kind not in bucket:
            bucket[kind] = factory(sc.api_key)
        return bucket[kind]


def drop_guest_clients(user_id: int) -> None:
    with _guest_clients_lock:
        _guest_clients.pop(user_id, None)


def _guest_key_bound() -> bool:
    sc = scope.current()
    return sc is not None and sc.kind == scope.GUEST and bool(sc.api_key)


def _get_proposer() -> LLMProposer:
    global _proposer
    if _guest_key_bound():
        return _guest_client("proposer", lambda k: LLMProposer(api_key=k))
    if _proposer is None:
        _proposer = LLMProposer()
    return _proposer


def _get_extractor() -> ClaimExtractor:
    global _extractor
    if _guest_key_bound():
        return _guest_client("extractor", lambda k: ClaimExtractor(api_key=k))
    if _extractor is None:
        _extractor = ClaimExtractor()
    return _extractor


def _get_norm_extractor():
    """Second extractor, for act-thick corpora. Imported lazily so chainlab is
    never on the import path of a run that does not use it."""
    global _norm_extractor
    if _guest_key_bound():
        from chainlab.norm_extractor import NormExtractor
        return _guest_client("norm", lambda k: NormExtractor(api_key=k))
    if _norm_extractor is None:
        from chainlab.norm_extractor import NormExtractor
        _norm_extractor = NormExtractor()
    return _norm_extractor


def _gate_policy(faithful: bool = False) -> GatePolicy:
    # fidelity-mode-spec.md FM-4: faithful extraction forces annotate --
    # lint/reasoner clashes are flagged and committed as-asserted, never
    # repaired or content-resampled, regardless of GATE_POLICY.
    if faithful:
        return GatePolicy.ANNOTATE
    try:
        return GatePolicy(config.GATE_POLICY)
    except ValueError:
        return GatePolicy.REJECT_RESAMPLE


def _active_fidelity() -> str:
    """Fidelity mode of the active ontology (FM-1/FM-2); curated on any error."""
    try:
        return _get_registry().fidelity()
    except Exception:
        return "curated"


def _run_coherence_gate(proposal, mgr, proposer, ctx, session_id, context=None,
                        faithful=False, exclude_axioms=None, extra_rules=None):
    """Run the coherence gate under the configured policy and log the events.

    Returns the GateRun. The caller decides what to do with GateRun.outcome and
    GateRun.proposal (which may be a repaired/resampled rewrite of the input).
    """
    utterance = proposal.utterance

    def resample_fn(prev_proposal, gate_result, neighborhood):
        scope = (
            "Regenerate the local neighborhood of axioms for this claim"
            if neighborhood
            else "Re-propose this claim"
        )
        if getattr(gate_result, "violations", None):
            # Construction tier: feed the structured rule/rewrite guidance back
            # so the proposer self-corrects the prohibited constructions.
            fixes = "\n".join(
                f"- [{v['rule']}] '{v['offending_term']}': {v['suggested_rewrite']}"
                for v in gate_result.violations
            )
            note = (
                f"\n\nCONSTRAINT: a previous attempt used prohibited "
                f"constructions. {scope}, applying each fix below. Prefer "
                f"individuals + BFO object-property assertions + class "
                f"expressions over minting new classes; never name a class for "
                f"an absence or a relation.\n{fixes}"
            )
        else:
            note = (
                f"\n\nCONSTRAINT: a previous attempt violated BFO coherence. "
                f"{gate_result.reason} {scope} so that no class is placed under "
                f"two disjoint BFO categories. Choose a single coherent BFO genus."
            )
        try:
            return proposer.propose(
                utterance=utterance + note,
                session_id=session_id,
                working_classes=ctx["working_classes"],
                known_individuals=ctx["known_individuals"],
                relevant_classes=ctx.get("relevant_classes"),
                extra_rules=(extra_rules if extra_rules is not None
                             else _proposer_extra_rules()),
            )
        except Exception:
            return None

    chain_findings: list = []
    run = gate_mod.run_with_policy(
        proposal,
        mgr,
        policy=_gate_policy(faithful),
        resample_fn=resample_fn,
        run_reasoner=config.GATE_RUN_REASONER,
        max_attempts=config.GATE_MAX_ATTEMPTS,
        run_construction=config.ENABLE_CONSTRUCTION_LINTER,
        strict_closed_vocab=config.STRICT_CLOSED_VOCAB,
        exclude_axioms=exclude_axioms,
        chain_active=_chain_active(mgr),
        findings_out=chain_findings,
        fidelity="faithful" if faithful else "curated",
    )
    _record_chain_findings(mgr, chain_findings)

    if run.result.degraded:
        # FM-10: reasoner tier was skipped because the coherent view itself
        # is incoherent (ledger reconstruction incomplete). Log loudly.
        log.warning(
            "Coherence gate DEGRADED for session %s: %s",
            session_id, run.result.reason,
        )

    # Stamp the (possibly rewritten) proposal with the gate verdict.
    final = run.proposal
    final.gate_outcome = run.outcome.value
    final.gate_tier = run.result.tier.value
    final.gate_reason = run.result.reason or None
    if run.events:
        final.gate_policy_action = run.events[-1].get("policy_action")

    log_gate_events(session_id, run.events, context=context)
    return run


def _budget_and_kext_notes(proposal, mgr) -> list[str]:
    """Soft class-count budget (FR-7) + kernel-extension paper trail (spec §8).

    Never blocks a commit; surfaces warnings so proliferation and
    kernel-extension requests are visible rather than silently accepted.
    """
    notes: list[str] = []
    new_classes = [
        e for e in proposal.entities
        if getattr(e, "kind", None) == "class"
        and getattr(e, "is_new", False)
        and not getattr(e, "existing_iri", None)
    ]
    n = len(new_classes)
    if config.CLASS_BUDGET_PER_PROPOSAL and n > config.CLASS_BUDGET_PER_PROPOSAL:
        names = ", ".join(
            (e.iri_suggestion or e.label) for e in new_classes
        )
        notes.append(
            f"class-budget: this proposal mints {n} new classes "
            f"(soft cap {config.CLASS_BUDGET_PER_PROPOSAL}); prefer individuals "
            f"and BFO property assertions over new classes. New: {names}"
        )
    if config.CLASS_BUDGET_WARN_TOTAL:
        try:
            total = mgr.stats().get("num_classes", 0)
            if total > config.CLASS_BUDGET_WARN_TOTAL:
                notes.append(
                    f"class-proliferation: the working ontology now has {total} "
                    f"classes (> {config.CLASS_BUDGET_WARN_TOTAL})."
                )
        except Exception:
            pass
    # §8: structured kernel-extension-requests. Persisted as *.kext.json for
    # human review (best-effort) and surfaced as notes. Never blocks the commit.
    requests = kext_mod.collect(proposal, config.KERNEL_VERSION_IRI)
    for req in requests:
        try:
            kext_dir = Path(mgr.working_path).resolve().parent / "kext"
            kext_mod.persist(req, kext_dir)
        except Exception:
            pass  # the paper trail is advisory; never fail a commit over it
        detail = req.term + (f" -- {req.justification}" if req.justification else "")
        notes.append(f"kernel-extension-request [{req.id}]: {detail}")
    return notes


def _apply_scaffolding(proposal, mgr, session_id) -> list[dict]:
    """Add the BFO constraint a dependent-continuant class requires, then verify.

    Runs after a class is committed. The scaffolding is validated by a coherence
    dry-run; if it somehow makes the ontology incoherent it is rolled back, so
    the scaffolding can never introduce a clash (SPEC Task 4).
    """
    if not config.ENABLE_SCAFFOLDING:
        return []
    directives = gate_mod.scaffolding_directives(proposal, mgr)
    if not directives:
        return []

    # Amortized save (change 7): the backup/rollback below works on disk
    # bytes and _load()s on rollback, so the file must reflect the in-memory
    # world (including this claim's just-applied commit) before scaffolding
    # touches it — else a rollback would silently drop the unsaved window.
    if not config.SAVE_EVERY_COMMIT and getattr(mgr, "unsaved_commits", 0) > 0:
        mgr.save()

    backup = mgr.working_path.read_bytes() if mgr.working_path.exists() else None
    applied = gate_mod.apply_scaffolding(directives, mgr)
    if not applied:
        return []
    mgr.save()

    coherent, _unsat, _detail = mgr.check_coherence_dry_run(
        Proposal(session_id=session_id, utterance="")
    )
    if not coherent:
        if backup is not None:
            mgr.working_path.write_bytes(backup)
        mgr._load()
        log_event(session_id, "scaffold_rollback",
                  {"directives": directives})
        return []

    log_event(session_id, "scaffold", {"applied": applied})
    return applied


def _ledger_faithful_commit(mgr, proposal, gate_run, session_id,
                            provenance) -> str | None:
    """Record evidence after a faithful-mode commit (FM-7/FM-8).

    Two sources, mutually exclusive by construction (a FLAGged commit skips
    the post-commit verify): a gate FLAG carrying the pre-commit diagnosis,
    or a post-commit verify that found NEW incoherence (retroactive ABox
    clash). Returns the ledger entry id, or None when the commit was coherent.
    Never raises -- evidence recording must not fail a commit that fidelity
    says stands.
    """
    try:
        if gate_run is not None and gate_run.outcome == GateOutcome.FLAG:
            result = gate_run.result
        elif getattr(mgr, "last_commit_incoherence", None):
            detail = mgr.last_commit_incoherence.get("detail", "")
            unsat = []
            if "unsatisfiable classes:" in detail:
                unsat = [
                    s.strip() for s in
                    detail.split("unsatisfiable classes:", 1)[1].split("\n")[0].split(",")
                    if s.strip()
                ]
            result = gate_mod.GateResult(
                outcome=gate_mod.GateOutcome.FLAG,
                tier=gate_mod.GateTier.REASONER,
                reason=f"post-commit incoherence: {detail}",
                unsat_classes=unsat,
            )
        else:
            return None

        subjects = [result.subject] if result.subject else []
        subjects += [iri for iri in result.unsat_classes if iri not in subjects]
        exclude = gate_mod.clash_exclusion_triples(proposal, result)
        entry_id = ledger_mod.record_flag(
            mgr, proposal, result.to_dict(), exclude, subjects,
            provenance=provenance,
        )
        log_event(session_id, "incoherence_flagged", {
            "ledger_id": entry_id,
            "subjects": subjects,
            "reason": result.reason,
            "exclude_axioms": exclude,
            **{k: v for k, v in (provenance or {}).items()
               if k in ("job_id", "claim_id")},
        })
        return entry_id
    except Exception:
        log.exception("Failed to record incoherence ledger entry")
        return None


def _fol_audit_on_complete(job_id: str, state: dict) -> str | None:
    """End-of-job FOL audit hook (fol-gate-spec.md FG-2.2).

    Evidence-only and best-effort: runs once after a feed job completes,
    writes the R-1 record under the ontology's sessions/ directory, and
    returns a one-line summary for the completion notification. Never blocks
    or fails the job; disabled unless FOL_GATE_ENABLED and the prover9/mace4
    binaries are present.
    """
    if not config.FOL_GATE_ENABLED:
        return None
    try:
        from . import fol_gate

        if not fol_gate.binaries_available():
            return None
        mgr = _get_manager()
        record = fol_gate.audit(mgr.working_path, mode="B", probes=True)
        return fol_gate.summarize(record)
    except Exception as e:
        log.exception("FOL audit failed for job %s", job_id)
        return f"FOL audit failed: {e}"


# ---------------------------------------------------------------------------
# Phase 3: per-request ontology resolution
# ---------------------------------------------------------------------------

def _resolve_ontology_for_read(name: str | None):
    """Return (manager, resolved_name) for a read endpoint.

    If `name` is None, returns the active manager. If `name` is given
    but unknown, raises KeyError which the caller should map to 404.
    """
    reg = _get_registry()
    if name is None:
        return reg.active_manager(), reg.active_name()
    mgr = reg.get(name)  # raises OntologyNotFoundError (a KeyError) if absent
    return mgr, name


def _ontology_query_arg():
    """Read the ?ontology=NAME query string, or None."""
    return request.args.get("ontology", None)


def _coverage_extra_rules() -> str:
    """Coverage-aware proposer rules IFF the active ontology is coverage-profile.

    Returns "" for every other ontology, so existing feeds' prompts stay
    byte-identical (prompt-cache preserved). Any error -> "" (fail safe)."""
    try:
        from . import llm_proposer
        name = Path(_get_manager().working_path).resolve().parent.name
        man = _get_registry().manifest(name)
        if man.get("kernel_profile") == "coverage":
            return llm_proposer.coverage_rules()
    except Exception:
        pass
    return ""


def _recognition_extra_rules() -> str:
    """Chain-aware proposer rules IFF the active ontology declares an
    institutional recognition profile (SPEC P3).

    Returns "" for scientific-reference ontologies, so existing feeds' prompts
    stay byte-identical (prompt-cache preserved). Any error -> "" (fail safe)."""
    try:
        from . import llm_proposer
        name = Path(_get_manager().working_path).resolve().parent.name
        profile = _get_registry().recognition_profile(name)
        return llm_proposer.recognition_rules(profile)
    except Exception:
        return ""


def _proposer_extra_rules(claim: dict | None = None) -> str:
    """All profile-conditional proposer rules for the active ontology, plus
    the legal-source rules (SPEC-legal-drafting.md 4.1) when ``claim`` came
    from the legal extraction profile. Philosophy claims: unchanged."""
    from . import legal_drafting

    legal = ""
    if legal_drafting.is_legal_claim(claim):
        from . import legal_kernel
        from . import legal_positions
        legal = (legal_drafting.LEGAL_RULES + "\n" + legal_kernel.kernel_rules()
                 + "\n" + legal_positions.RULES)
    else:
        # Any genre: grounded claims (verified quote, quantifier) get the
        # source-grounded rules G-0..G-5. Empty for pre-grounding claims.
        legal = legal_drafting.claim_rules(claim)
    return "".join(
        block for block in (_coverage_extra_rules(), _recognition_extra_rules(),
                            legal, _stated_quantities(claim))
        if block
    )


def _stated_quantities(claim: dict | None) -> str:
    """SPEC-extraction-precision 4.1: the quantities the parser finds in the
    claim's source text, shown to the proposer. PC-19 stays the check.
    "" when the claim states none (prompt unchanged). Never raises."""
    if not claim or not config.PROPOSER_STATED_QUANTITIES:
        return ""
    try:
        from . import quantities
        return quantities.stated_block(claim.get("source_quote") or "",
                                       claim.get("source_sentence") or "",
                                       claim.get("claim") or "")
    except Exception:
        log.exception("stated-quantities block failed")
        return ""


def _legal_pass(proposal, claim, mgr, faithful, session_id, job_id) -> tuple:
    """SPEC-legal-drafting.md 3.3 + 4.2 on one proposal of a grounded claim
    (any genre; the legal-only checks apply to legal claims).

    Returns ``(rejecting_findings, notes)``. Stamps verbatim provenance;
    curated mode repairs findings in place, faithful mode leaves the proposal
    as asserted. Every finding is recorded in legal_findings.jsonl. A no-op
    for claims extracted before grounding existed."""
    from . import legal_drafting

    if not legal_drafting.is_grounded_claim(claim):
        return [], []
    legal_drafting.stamp_provenance(proposal, claim)
    # Spec 6.2: one label per referent, in both modes (it governs what is
    # proposed, not what the text says).
    identity_notes = legal_drafting.resolve_identity(proposal, mgr)
    if legal_drafting.is_legal_claim(claim):
        # ODP-003/004 links the claim's own act supplies (both modes).
        from . import legal_positions
        identity_notes = identity_notes + legal_positions.complete(proposal, claim, mgr)
    findings = legal_drafting.check(proposal, claim, mgr)
    if not findings:
        return [], identity_notes
    mode = "faithful" if faithful else "curated"
    rejecting = legal_drafting.rejects(findings, faithful)
    if rejecting:
        action = "claim-rejected"
        notes = []
    elif faithful:
        action = "committed-as-asserted"
        notes = [f"legal-check {f['check']}: {f['detail']} (committed as asserted)"
                 for f in findings]
    else:
        action = "repaired"
        notes = legal_drafting.repair(proposal, findings, mgr)
    legal_drafting.record_findings(mgr.working_path, claim, findings, mode,
                                   action, job_id=job_id)
    log_event(session_id, "legal_check", {
        "job_id": job_id, "claim_id": claim.get("id"), "fidelity": mode,
        "action": action, "findings": findings})
    return rejecting, identity_notes + notes


def _legal_prepare(mgr, claim) -> None:
    """Before a legal claim is proposed: the LOF kernel is in the ontology
    (L5) and the claim's act is in the graph as content, enactment and
    document (spec 2.2). Recorded in the manifest. Never raises."""
    from . import legal_kernel
    try:
        merged = legal_kernel.merge_lof(mgr)
        legal_kernel.ensure_act(mgr, claim.get("act_id") or "",
                                claim.get("act_title") or "")
        reg = _get_registry()
        name = Path(mgr.working_path).resolve().parent.name
        man = reg.manifest(name)
        kernels = sorted(set(man.get("kernels") or []) | {"lof"})
        acts = list(man.get("legal_acts") or [])
        if claim.get("act_id") and claim["act_id"] not in [a.get("act_id") for a in acts]:
            acts.append({"act_id": claim["act_id"], "title": claim.get("act_title") or ""})
        if merged or kernels != (man.get("kernels") or []) or acts != (man.get("legal_acts") or []):
            reg.set_manifest_fields(name, kernels=kernels, legal_acts=acts)
    except Exception:
        log.exception("legal kernel/act preparation failed")


def _locate_claims(claims: list, chunk: str, chunk_locator: str) -> None:
    """SPEC-extraction-precision 4.5: give each non-legal claim the locator
    of the section its quote sits in (falling back to the chunk's starting
    locator). Never raises; leaves claims untouched when the text has no
    structure."""
    try:
        from . import text_structure
        sections = text_structure.split_sections(chunk)
        if not sections and not chunk_locator:
            return
        for c in claims:
            if c.get("locator"):
                continue
            loc = text_structure.locate(c.get("source_quote") or "", chunk, sections,
                                        default=chunk_locator)
            if loc:
                c["locator"] = loc
    except Exception:
        log.exception("locating claims failed")


def _cross_reference_audit(units, act_id: str) -> dict:
    """SPEC-extraction-precision 4.4 at extraction time: every internal
    citation in the source with its status; the unit inventory is saved
    next to the active ontology so committed claims' designators can be
    marked dangling. Never raises."""
    from . import cross_refs
    try:
        rep = cross_refs.audit(units)
        try:
            cross_refs.save_inventory(_get_manager().working_path, act_id, rep["inventory"])
        except Exception:
            log.exception("saving cross-reference inventory failed")
        return {"n_citations": len(rep["citations"]), "dangling": rep["dangling"][:200]}
    except Exception:
        log.exception("cross-reference audit failed")
        return {}


def _legal_after_commit(mgr, proposal, claim) -> list[str]:
    """Spec section 5 on a committed legal definition, plus the claim's
    internal citations as designators (SPEC-extraction-precision 4.4).
    Returns notes."""
    from . import legal_kernel
    notes: list[str] = []
    minted = []
    try:
        from . import cross_refs
        minted = cross_refs.record_designators(mgr, claim)
        for c in minted:
            if c["status"] in ("absent", "reserved", "repealed"):
                notes.append(f"dangling-citation: '{c['text']}' in {c['cited_from']} cites a unit "
                             f"that is {c['status']} (ODP-005)")
    except Exception:
        log.exception("recording designators failed")
    try:
        rec = legal_kernel.record_definition(mgr, proposal, claim)
    except Exception:
        log.exception("recording legal definition failed")
        return notes
    if not rec:
        if minted:
            mgr.save()
        return notes
    if rec["action"] == "scoped-senses":
        return notes + [f"scoped-definition: '{rec['class'].rsplit('#', 1)[-1]}' is defined differently "
                f"in {', '.join(rec['differs_from'])} and {rec['act_id']}; one sense per act"]
    return notes + [f"definition: {rec['action']} ({rec['act_id']} {rec['locator']})"]


def _legal_on_complete(job_id: str) -> dict | None:
    """Spec section 7 at job completion: the draft report and the finished
    release copy, for jobs with legal claims. Never raises."""
    from . import legal_report
    try:
        job = jobs_store.load_job(job_id)
        if not legal_report.legal_claims(job):
            return None
        return _legal_build_outputs(job, _get_manager())
    except Exception:
        log.exception("legal draft report failed for job %s", job_id)
        return None


def _legal_build_outputs(job: dict, mgr) -> dict:
    from . import legal_report
    from .ontology_manager import WORKING_IRI
    mgr.save()
    name = Path(mgr.working_path).resolve().parent.name
    try:
        man = _get_registry().manifest(name)
    except Exception:
        man = {}
    man.setdefault("name", name)
    acts = man.get("legal_acts") or [
        {"act_id": c.get("act_id"), "title": c.get("act_title")}
        for c in legal_report.legal_claims(job) if c.get("act_id")]
    release = legal_report.finish(Path(mgr.working_path), Path(mgr.bfo_path), man,
                                  acts, WORKING_IRI)
    report = legal_report.write_report(job, Path(mgr.working_path), WORKING_IRI,
                                       audit_path=Path(release["artifact"]))
    return {"release": release, "report_md": str(Path(mgr.working_path).parent / "draft-report.md"),
            "provenance": report["provenance"], "audit": report["audit"].get("status")}


def _chain_active(mgr=None) -> bool:
    """True when the active ontology declares an institutional recognition
    profile, so the PC-9..PC-13 chain rules apply (SPEC P4)."""
    try:
        mgr = mgr or _get_manager()
        name = Path(mgr.working_path).resolve().parent.name
        return bool(_get_registry().recognition_profile(name).get("has_chain"))
    except Exception:
        return False


def _record_chain_findings(mgr, findings: list) -> None:
    """Ledger the typed source findings the chain rules recorded (SPEC P5).

    Never raises: a ledger write must not fail a proposal.
    """
    if not findings:
        return
    try:
        ledger_mod.record_kernel_findings(
            Path(mgr.working_path), findings, source="construction"
        )
    except Exception as e:
        log.warning("kernel finding ledger write skipped: %s", e)


def _not_found_response(name: str):
    return jsonify({
        "status": "error",
        "error": f"ontology not found: {name!r}",
    }), 404


def _active_is_finalized() -> bool:
    """True iff the active ontology's manifest declares status=='finalized'.

    Used to guard write endpoints. Phase 4 is what actually sets that
    status; for now this returns False in normal operation.
    """
    try:
        reg = _get_registry()
        manifest = reg.manifest(reg.active_name())
        return manifest.get("status") == "finalized"
    except Exception:
        return False


def _finalized_guard_response():
    reg = _get_registry()
    return jsonify({
        "status": "error",
        "error": (
            f"active ontology {reg.active_name()!r} is finalized; "
            f"writes are disabled. Create a new active ontology first."
        ),
    }), 409


def _count_pending(job_id: str) -> int:
    job = jobs_store.load_job(job_id)
    return sum(1 for c in job["claims"]
               if c["status"] == "pending" and c.get("approved"))


def _emit_claim_timing(session_id: str, job_id: str, claim_id,
                       proposal_id, verdict, committed: bool,
                       gate_attempts, mgr, t_claim: float) -> None:
    """Emit one "claim_timing" event (SPEC-bfo-agent-speed.md Step 0).

    ``ms`` carries the per-phase timings accumulated in :mod:`app.timing`
    plus a wall-clock ``total`` measured from claim selection. Pure
    instrumentation: guarded by TIMING_INSTRUMENTATION and wrapped so a
    telemetry failure can never break the feed.
    """
    if not config.TIMING_INSTRUMENTATION:
        return
    try:
        ms = timing.snapshot()
        ms["total"] = round((time.perf_counter() - t_claim) * 1000, 1)
        st = mgr.stats()
        log_event(session_id, "claim_timing", {
            "job_id": job_id,
            "claim_id": claim_id,
            "proposal_id": proposal_id,
            "verdict": verdict,
            "committed": committed,
            "gate_attempts": gate_attempts,
            "ms": ms,
            "stats": {"classes": st.get("num_classes"),
                      "individuals": st.get("num_individuals")},
        })
    except Exception as e:  # noqa: BLE001 — never break the feed for telemetry
        log.warning("claim_timing emission failed: %s", e)


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ledger_checkpoint_incoherence(mgr, report: dict, job_id: str,
                                   suspect_from, suspect_to,
                                   kind: str = "checkpoint") -> str | None:
    """Faithful mode: a failed full-graph certificate is evidence, not a
    defect to fix (extraction-fidelity principle). One incoherence-ledger
    entry records the finding with checkpoint provenance; feeding continues.
    Never raises -- evidence recording must not stop a faithful run."""
    try:
        return ledger_mod.append(mgr.working_path, {
            "mode": "faithful",
            "subjects": report.get("unsat_classes") or [],
            "tier": kind,
            "gate_result": {"reason": report.get("detail")},
            "exclude_axioms": [],
            "provenance": {
                "checkpoint": True,
                "kind": kind,
                "job_id": job_id,
                "claim_window": [suspect_from, suspect_to],
            },
        })
    except Exception:
        log.exception("Failed to ledger %s-verify incoherence", kind)
        return None


def _ledger_quarantine(mgr, removed: list[str], job_id: str,
                       suspect_from, suspect_to,
                       kind: str = "checkpoint") -> str | None:
    """Curated self-heal: record the classes a failed certificate named
    unsatisfiable and that the checkpoint then quarantined. Distinct ledger
    mode ("curated_quarantine") from the faithful evidence path so an audit
    can tell "left in place, flagged" (faithful) from "removed to keep the
    artifact coherent" (curated). Never raises."""
    try:
        return ledger_mod.append(mgr.working_path, {
            "mode": "curated_quarantine",
            "subjects": removed,
            "tier": kind,
            "gate_result": {
                "reason": "reduced-world false-coherent commit removed by "
                          "self-healing checkpoint",
            },
            "exclude_axioms": [],
            "provenance": {
                "self_heal": True,
                "kind": kind,
                "job_id": job_id,
                "claim_window": [suspect_from, suspect_to],
            },
        })
    except Exception:
        log.exception("Failed to ledger %s self-heal quarantine", kind)
        return None


def _self_heal_unsat(mgr, report: dict, job_id: str, session_id: str | None,
                     suspect_from, suspect_to, kind: str) -> dict:
    """Curated self-heal for a failed full-graph certificate (opt-in via
    config.CHECKPOINT_SELF_HEAL). Quarantine the classes the certificate names
    unsatisfiable, git-commit + ledger the removal, and re-certify; repeat up
    to CHECKPOINT_SELF_HEAL_MAX_ROUNDS to absorb any cascade the first sweep
    exposes.

    A BARE inconsistency (HermiT reports the ontology inconsistent and raises
    before naming any unsatisfiable class -- the icd11bfo_v2 ABox case) leaves
    the class loop with nothing to quarantine. When CHECKPOINT_SELF_HEAL_ABOX
    is set we then isolate the individuals responsible (mgr
    .isolate_inconsistency_culprits) and quarantine those instead, so an ABox
    clash no longer pauses the run forever. If isolation still cannot restore
    consistency the caller pauses, as before.

    Caller must hold the module _lock (mutates and saves the working world).
    Returns {"ok", "removed", "report"} where report is the final certificate.
    """
    removed: list[str] = []
    cur = report
    rounds = 0

    # Content-preserving realizable-misuse repair FIRST (retype/re-relate/relax/
    # drop-complement), so a translation defect is healed instead of quarantined.
    # Only classes this cannot heal fall through to the destructive quarantine.
    repaired: list[dict] = []
    if config.CHECKPOINT_REALIZABLE_REPAIR and not cur.get("ok"):
        try:
            from . import realizable_misuse, incoherence_ledger
            mgr.save()  # repair operates on the saved artifact
            res = realizable_misuse.repair_file(mgr.working_path, mgr.bfo_path)
            if res.transforms:
                mgr._load()  # reload the content-preservingly repaired artifact
                repaired = res.transforms
                incoherence_ledger.record_realizable_misuse(
                    mgr.working_path, res.transforms, repaired=True)
                if res.remaining:
                    incoherence_ledger.record_realizable_misuse(
                        mgr.working_path, res.remaining, repaired=False)
                names = ", ".join(t["class"] for t in res.transforms)
                git_commit_working_ontology(
                    session_id or f"self-heal-{job_id}", f"self-heal-{kind}",
                    f"realizable-misuse repair ({kind}): "
                    f"{len(res.transforms)} content-preserving transform(s) "
                    f"[{names}]",
                )
                log_event(session_id, "checkpoint_realizable_repair", {
                    "job_id": job_id, "kind": kind,
                    "transforms": res.transforms,
                    "before_unsat": res.before_unsat,
                    "after_unsat": res.after_unsat,
                })
                cur = mgr.verify_full(exclude_axioms=None)
        except Exception:  # noqa: BLE001 -- never let repair crash the checkpoint
            log.warning("self-heal: realizable-misuse repair failed",
                        exc_info=True)

    for _ in range(max(1, config.CHECKPOINT_SELF_HEAL_MAX_ROUNDS)):
        unsat = cur.get("unsat_classes") or []
        if not unsat:
            break  # inconsistent with no named class -> unhealable
        gone = mgr.quarantine_classes(unsat)
        if not gone:
            break  # nothing resolvable -> give up, let caller pause
        rounds += 1
        removed.extend(gone)
        names = ", ".join(i.rsplit("#", 1)[-1].rsplit("/", 1)[-1]
                          for i in gone)
        git_commit_working_ontology(
            session_id or f"self-heal-{job_id}", f"self-heal-{kind}",
            f"quarantine {len(gone)} unsatisfiable class(es) "
            f"({kind} self-heal): {names}",
        )
        cur = mgr.verify_full(exclude_axioms=None)  # curated: no exclusions
        if cur["ok"]:
            break

    # ABox self-heal (icd11bfo_v2 case): a BARE inconsistency leaves the class
    # loop above with nothing to quarantine (HermiT raises before naming an
    # unsatisfiable class). Isolate the individuals responsible and quarantine
    # those instead. Runs only when class quarantine did not already clear the
    # artifact, so the per-individual reasoning stays off the happy path.
    if (not cur["ok"] and not (cur.get("unsat_classes") or [])
            and config.CHECKPOINT_SELF_HEAL_ABOX):
        culprits = mgr.isolate_inconsistency_culprits(
            max_reason_calls=config.CHECKPOINT_SELF_HEAL_MAX_INDIVIDUALS
        )
        if culprits:
            gone = mgr.quarantine_classes(culprits)  # generic destroy-by-IRI
            if gone:
                rounds += 1
                removed.extend(gone)
                names = ", ".join(i.rsplit("#", 1)[-1].rsplit("/", 1)[-1]
                                  for i in gone)
                git_commit_working_ontology(
                    session_id or f"self-heal-{job_id}", f"self-heal-{kind}",
                    f"quarantine {len(gone)} inconsistency-culprit "
                    f"individual(s) ({kind} ABox self-heal): {names}",
                )
                cur = mgr.verify_full(exclude_axioms=None)

    if removed:
        _ledger_quarantine(mgr, removed, job_id, suspect_from, suspect_to,
                           kind)
        log_event(session_id, "checkpoint_self_heal", {
            "job_id": job_id,
            "kind": kind,
            "removed": removed,
            "rounds": rounds,
            "ok": cur["ok"],
            "detail": cur.get("detail"),
            "claim_window": [suspect_from, suspect_to],
        })
        job_runner._notify(
            f"BFO self-heal ({kind}): quarantined "
            f"{len(removed)} unsat class(es)",
            f"job {job_id}: removed {removed}; "
            f"artifact {'coherent again' if cur['ok'] else 'STILL failing'}",
        )
    return {"ok": cur["ok"], "removed": removed, "report": cur}


def _flush_unsaved_locked(mgr, job_id: str | None, session_id: str | None,
                          watermark_claim_id: int | None,
                          reason: str) -> bool:
    """Persist unsaved in-memory commits (SPEC-bfo-agent-speed.md change 7).

    Caller must hold the module _lock. Saves the working file, git-commits
    it, and advances the job's last_saved_claim_id watermark so crash
    recovery never resets claims that are actually on disk. No-op when
    nothing is unsaved.
    """
    if getattr(mgr, "unsaved_commits", 0) <= 0:
        return False
    unsaved = mgr.unsaved_commits
    mgr.save()
    git_commit_working_ontology(
        session_id or "amortized-save", f"flush-{reason}",
        f"amortized save flush ({reason}, {unsaved} commit(s))",
    )
    if job_id is not None:
        if watermark_claim_id is None:
            job = jobs_store.load_job(job_id)
            committed = [c["id"] for c in job.get("claims", [])
                         if c.get("status") == "committed"]
            watermark_claim_id = max(committed) if committed else 0
        jobs_store.bump_feed_state(
            job_id, last_saved_claim_id=watermark_claim_id
        )
    if session_id:
        log_event(session_id, "amortized_save", {
            "reason": reason,
            "unsaved_commits": unsaved,
            "job_id": job_id,
            "last_saved_claim_id": watermark_claim_id,
        })
    return True


def flush_working_ontology(job_id: str | None = None,
                           reason: str = "flush") -> bool:
    """Public flush point for amortized save: pause/runner exit and graceful
    shutdown. With no job_id, every job currently marked feeding gets its
    watermark advanced (single-writer in practice). No-op unless
    SAVE_EVERY_COMMIT is off and unsaved commits exist.
    """
    if config.SAVE_EVERY_COMMIT:
        return False
    with _lock:
        try:
            mgr = _get_manager()
        except Exception:
            return False  # no active ontology yet; nothing to flush
        if getattr(mgr, "unsaved_commits", 0) <= 0:
            return False
        if job_id is not None:
            job_ids = [job_id]
        else:
            job_ids = [j["job_id"] for j in jobs_store.list_jobs()
                       if j.get("status") == "feeding"]
        session_id = None
        if job_ids:
            try:
                session_id = jobs_store.load_job(job_ids[0]).get("session_id")
            except Exception:  # noqa: BLE001 — flush must not raise
                pass
        flushed = _flush_unsaved_locked(
            mgr, job_ids[0] if job_ids else None, session_id, None, reason
        )
        # Multi-job edge: advance the remaining feeding jobs' watermarks too.
        for extra in job_ids[1:]:
            try:
                job = jobs_store.load_job(extra)
                committed = [c["id"] for c in job.get("claims", [])
                             if c.get("status") == "committed"]
                jobs_store.bump_feed_state(
                    extra,
                    last_saved_claim_id=max(committed) if committed else 0,
                )
            except Exception:  # noqa: BLE001
                pass
        return flushed


def _flush_at_exit() -> None:
    """Graceful-shutdown backstop (atexit): a clean SIGTERM/exit persists
    whatever the amortized-save mode is still holding in memory."""
    if _registry is None:
        return  # nothing was ever loaded, so nothing can be unsaved
    try:
        flush_working_ontology(reason="shutdown")
    except Exception:  # noqa: BLE001 — never raise during interpreter exit
        pass


atexit.register(_flush_at_exit)


def _prepare_amortized_resume(job_id: str) -> list[int]:
    """Crash recovery for amortized save (SPEC-bfo-agent-speed.md change 7),
    run before a job's feed loop (re)starts.

    A crash between saves loses the in-memory commits, so claims recorded
    committed after the last on-disk save watermark are reset to pending and
    re-feed through the full path (bounded to <= FULL_VERIFY_EVERY_K
    re-proposals; stable IRIs plus the reservation map converge on the same
    entities). When the live process still holds the unsaved commits
    (plain pause/resume, no restart), nothing was lost and nothing is reset.
    A None watermark means this is the job's first run under amortized save:
    memory equals disk right now, so the current committed set becomes the
    saved baseline. Returns the reset claim ids.
    """
    if config.SAVE_EVERY_COMMIT:
        return []
    with _lock:
        try:
            mgr = _get_manager()
        except Exception:
            return []
        if getattr(mgr, "unsaved_commits", 0) > 0:
            return []  # live memory still holds them; flush will persist
        job = jobs_store.load_job(job_id)
        fs = jobs_store.get_feed_state(job)
        last_saved = fs.get("last_saved_claim_id")
        committed_ids = [c["id"] for c in job.get("claims", [])
                         if c.get("status") == "committed"]
        if last_saved is None:
            jobs_store.bump_feed_state(
                job_id,
                last_saved_claim_id=max(committed_ids) if committed_ids
                else 0,
            )
            return []
        stale = [cid for cid in committed_ids if cid > last_saved]
        if not stale:
            return []
        reset = jobs_store.reset_claims_pending(job_id, stale)
        log_event(job.get("session_id"), "resume_replay_reset", {
            "job_id": job_id,
            "claim_ids": reset,
            "last_saved_claim_id": last_saved,
            "reason": "committed after last on-disk save; memory lost",
        })
        return reset


def _maybe_checkpoint_verify(job_id: str, claim: dict, session_id: str,
                             mgr, faithful: bool,
                             exclusions) -> dict | None:
    """Bump the persisted commit counter and, every FULL_VERIFY_EVERY_K
    commits, run the full-graph HermiT certificate over the saved artifact
    (SPEC-bfo-agent-speed.md change 6). Called from _feed_one_core inside the
    module _lock, only when VERIFY_EVERY_COMMIT is off.

    Returns None to keep feeding, or a fatal-shaped dict when a curated
    checkpoint failed: the job is paused here and job_runner._run reads the
    "fatal" key as stop-the-loop-and-notify.
    """
    # With per-commit save still on, the just-committed claim is on disk, so
    # keep the save watermark fresh (protects against a later flip to
    # amortized save wrongly resetting these claims on crash recovery).
    extra = (
        {"last_saved_claim_id": claim["id"]}
        if config.SAVE_EVERY_COMMIT else {}
    )
    fs = jobs_store.bump_feed_state(
        job_id, increment={"commits_since_checkpoint": 1}, **extra
    )
    if fs["commits_since_checkpoint"] < config.FULL_VERIFY_EVERY_K:
        return None

    # Amortized save (change 7): the certificate judges the saved artifact,
    # so persist the unsaved window first. The checkpoint is the natural
    # save boundary.
    if not config.SAVE_EVERY_COMMIT:
        _flush_unsaved_locked(
            mgr, job_id, session_id, claim["id"], "checkpoint"
        )

    suspect_from = fs.get("last_verified_claim_id")
    report = mgr.verify_full(exclude_axioms=exclusions if faithful else None)
    log_event(session_id, "checkpoint_verify", {
        **report,
        "job_id": job_id,
        "suspect_from": suspect_from,
        "suspect_to": claim["id"],
    })

    if report["ok"] or faithful:
        if not report["ok"]:
            _ledger_checkpoint_incoherence(
                mgr, report, job_id, suspect_from, claim["id"]
            )
        jobs_store.bump_feed_state(
            job_id, commits_since_checkpoint=0,
            last_checkpoint_at=_utcnow_iso(),
            last_checkpoint_ok=report["ok"],
            last_verified_claim_id=claim["id"],
            checkpoint_fail_streak=0, self_heal_failed_at=None,
        )
        return None

    # Curated failure. Self-heal first (opt-in): the certificate names the
    # unsatisfiable classes, which are reduced-world false-coherent commits;
    # quarantine them and re-certify rather than stall the run.
    #
    # Checkpoint-loop guard: a curated failure leaves the counter untouched,
    # so after a pause every later claim re-certifies. If self-heal already
    # failed in this failure streak, re-running it (often ~25 min on a large
    # graph) just repeats the same outcome per claim -- the Tractatus stall
    # of 2026-11-27. Skip it and pause at once; job_health then offers the
    # remedies (switch to faithful, or fix the named classes and resume).
    fs_now = jobs_store.get_feed_state(jobs_store.load_job(job_id))
    heal_already_failed = fs_now.get("self_heal_failed_at") is not None
    heal_skipped = False
    if config.CHECKPOINT_SELF_HEAL and heal_already_failed:
        heal_skipped = True
        log_event(session_id, "checkpoint_self_heal_skipped", {
            "job_id": job_id, "claim_id": claim["id"],
            "self_heal_failed_at": fs_now.get("self_heal_failed_at"),
            "reason": "self-heal already failed in this failure streak",
        })
    elif config.CHECKPOINT_SELF_HEAL:
        healed = _self_heal_unsat(
            mgr, report, job_id, session_id, suspect_from, claim["id"],
            "checkpoint",
        )
        if healed["ok"]:
            jobs_store.bump_feed_state(
                job_id, commits_since_checkpoint=0,
                last_checkpoint_at=_utcnow_iso(), last_checkpoint_ok=True,
                last_verified_claim_id=claim["id"],
                checkpoint_fail_streak=0, self_heal_failed_at=None,
            )
            return None
        report = healed["report"]  # pause below with the post-heal detail
        jobs_store.bump_feed_state(job_id, self_heal_failed_at=claim["id"])

    # The user may have switched the ontology to faithful while a long heal
    # was running (job_health remedy "continue_faithful"). Honour it now:
    # ledger the incoherence as evidence and keep feeding instead of pausing.
    if _active_fidelity() == "faithful":
        _ledger_checkpoint_incoherence(
            mgr, report, job_id, suspect_from, claim["id"]
        )
        jobs_store.bump_feed_state(
            job_id, commits_since_checkpoint=0,
            last_checkpoint_at=_utcnow_iso(), last_checkpoint_ok=False,
            last_verified_claim_id=claim["id"],
            checkpoint_fail_streak=0, self_heal_failed_at=None,
        )
        return None

    # Pause with a <=K-claim suspect window. The counter and
    # last_verified_claim_id are left untouched so a resume re-runs the
    # certificate with the same bisection bounds. No auto-rollback:
    # evidence-first, the per-commit git history of working.owl makes
    # bisection tractable.
    jobs_store.bump_feed_state(
        job_id, last_checkpoint_at=_utcnow_iso(), last_checkpoint_ok=False,
        increment={"checkpoint_fail_streak": 1},
    )
    flipped: list[int] = []
    if config.CHECKPOINT_FAIL_MARK_REVIEW:
        flipped = jobs_store.mark_window_needs_review(
            job_id, suspect_from, claim["id"]
        )
    jobs_store.set_job_status(job_id, "paused")
    return {
        "fatal": "checkpoint_verify_failed",
        "error": (
            f"full-graph checkpoint failed after claim {claim['id']} "
            f"(suspect window {suspect_from}..{claim['id']}"
            + (f"; {len(flipped)} claim(s) flipped to needs_review"
               if flipped else "")
            + (" [self-heal skipped: it already failed at claim "
               f"{fs_now.get('self_heal_failed_at')}; see the job's health "
               "panel for remedies]" if heal_skipped else "")
            + f"): {report['detail']}"
        ),
    }


def _final_verify_before_complete(job_id: str, session_id: str) -> dict | None:
    """Mandatory full-graph certificate before a job is marked completed
    (SPEC-bfo-agent-speed.md change 6). Called from _feed_one_core's
    no-pending branch inside the module _lock, so both the server-side
    runner and manual stepping get it.

    Returns None when completion may proceed, or a fatal-shaped dict when a
    curated final pass failed (the job is paused instead of completed).
    """
    if not config.FINALIZE_REQUIRES_FULL_VERIFY:
        return None
    job = jobs_store.load_job(job_id)
    fs = jobs_store.get_feed_state(job)
    mgr = _get_manager()
    if (
        config.VERIFY_EVERY_COMMIT
        and fs.get("commits_since_checkpoint", 0) <= 0
        and getattr(mgr, "commits_since_full_verify", 0) <= 0
    ):
        return None  # every commit already carried the full certificate

    faithful = _active_fidelity() == "faithful"
    exclusions = (
        ledger_mod.exclusion_triples(mgr.working_path) if faithful else None
    )

    committed_ids = [c["id"] for c in job.get("claims", [])
                     if c.get("status") == "committed"]
    last_claim_id = max(committed_ids) if committed_ids else None

    # Amortized save (change 7): persist the tail window before the
    # certificate and advance the watermark — completion is a save boundary.
    if not config.SAVE_EVERY_COMMIT:
        _flush_unsaved_locked(
            mgr, job_id, session_id, last_claim_id or 0, "final"
        )

    report = mgr.verify_full(exclude_axioms=exclusions)
    log_event(session_id, "final_verify", {**report, "job_id": job_id})

    if report["ok"] or faithful:
        if not report["ok"]:
            _ledger_checkpoint_incoherence(
                mgr, report, job_id,
                fs.get("last_verified_claim_id"), last_claim_id,
                kind="final",
            )
        jobs_store.bump_feed_state(
            job_id, commits_since_checkpoint=0,
            last_checkpoint_at=_utcnow_iso(),
            last_checkpoint_ok=report["ok"],
            last_verified_claim_id=last_claim_id,
        )
        return None

    # Curated failure. Self-heal first (opt-in) so a lone poison class does
    # not block completion of an otherwise-finished run.
    if config.CHECKPOINT_SELF_HEAL:
        healed = _self_heal_unsat(
            mgr, report, job_id, session_id,
            fs.get("last_verified_claim_id"), last_claim_id, "final",
        )
        if healed["ok"]:
            jobs_store.bump_feed_state(
                job_id, commits_since_checkpoint=0,
                last_checkpoint_at=_utcnow_iso(), last_checkpoint_ok=True,
                last_verified_claim_id=last_claim_id,
            )
            return None
        report = healed["report"]

    # Pause instead of completing. job_runner._fail notifies; the job stays
    # resumable once the operator bisects the offending commit out of
    # working.owl's git history.
    jobs_store.bump_feed_state(
        job_id, last_checkpoint_at=_utcnow_iso(), last_checkpoint_ok=False
    )
    jobs_store.set_job_status(job_id, "paused")
    return {
        "fatal": "final_verify_failed",
        "error": f"final full verification failed: {report['detail']}",
    }


def _job_fidelity(job: dict) -> str:
    """Fidelity of the job's own ontology (active one if unbound)."""
    try:
        return _get_registry().fidelity(job.get("ontology"))
    except Exception:  # noqa: BLE001
        return "curated"


def _job_health(job: dict, runner: dict | None) -> dict:
    """job_health verdict for a job; never raises into a progress poll."""
    try:
        return job_health.diagnose(
            job, runner,
            job_health.tail_events(session_path(job["session_id"])),
            jobs_store.get_feed_state(job), _job_fidelity(job),
            config.FEED_STALL_TIMEOUT_SECONDS,
            active_ontology=_get_registry().active_name(),
        )
    except Exception as e:  # noqa: BLE001
        log.warning("job health diagnosis failed: %s", e)
        return {"state": "unknown", "level": "warn",
                "headline": "Health unknown", "detail": str(e),
                "remedies": []}


def _resume_verify(job_id: str) -> bool:
    """Boot-resume certificate (SPEC-bfo-agent-speed.md change 6): a job
    interrupted with unverified commits gets one verify_full before its feed
    loop restarts. Passed to job_runner.resume_incomplete; runs inside the
    runner thread so boot is never blocked.

    Returns True to resume feeding. False (curated failure) makes the runner
    pause the job and notify instead of resuming. Fails open on mechanical
    errors -- the mandatory completion pass remains the backstop.
    """
    try:
        # Amortized-save crash recovery (change 7) runs first: claims
        # committed after the last on-disk save are reset to pending before
        # the certificate judges (and before feeding trusts) the disk state.
        _prepare_amortized_resume(job_id)
        job = jobs_store.load_job(job_id)
        fs = jobs_store.get_feed_state(job)
        if fs.get("commits_since_checkpoint", 0) <= 0:
            return True
        session_id = job.get("session_id")
        with _lock:
            mgr = _get_manager()
            faithful = _active_fidelity() == "faithful"
            exclusions = (
                ledger_mod.exclusion_triples(mgr.working_path)
                if faithful else None
            )
            report = mgr.verify_full(exclude_axioms=exclusions)
        log_event(session_id, "resume_verify", {**report, "job_id": job_id})
        committed_ids = [c["id"] for c in job.get("claims", [])
                         if c.get("status") == "committed"]
        last_claim_id = max(committed_ids) if committed_ids else None
        if report["ok"] or faithful:
            if not report["ok"]:
                _ledger_checkpoint_incoherence(
                    mgr, report, job_id,
                    fs.get("last_verified_claim_id"), last_claim_id,
                    kind="resume",
                )
            jobs_store.bump_feed_state(
                job_id, commits_since_checkpoint=0,
                last_checkpoint_at=_utcnow_iso(),
                last_checkpoint_ok=report["ok"],
                last_verified_claim_id=last_claim_id,
            )
            return True
        # Curated failure. Self-heal first (opt-in): quarantine the named
        # unsatisfiable classes and re-certify so a resume clears standing
        # poison instead of refusing to restart the feed.
        # Same checkpoint-loop guard as _maybe_checkpoint_verify: never
        # re-run a self-heal that already failed in this failure streak.
        if (config.CHECKPOINT_SELF_HEAL and not faithful
                and fs.get("self_heal_failed_at") is None):
            with _lock:
                healed = _self_heal_unsat(
                    mgr, report, job_id, session_id,
                    fs.get("last_verified_claim_id"), last_claim_id, "resume",
                )
            if healed["ok"]:
                jobs_store.bump_feed_state(
                    job_id, commits_since_checkpoint=0,
                    last_checkpoint_at=_utcnow_iso(), last_checkpoint_ok=True,
                    last_verified_claim_id=last_claim_id,
                    checkpoint_fail_streak=0, self_heal_failed_at=None,
                )
                return True
            jobs_store.bump_feed_state(
                job_id, self_heal_failed_at=last_claim_id)
        jobs_store.bump_feed_state(
            job_id, last_checkpoint_at=_utcnow_iso(),
            last_checkpoint_ok=False,
            increment={"checkpoint_fail_streak": 1},
        )
        return False
    except Exception as e:  # noqa: BLE001 — never brick boot-resume
        log.warning("resume_verify failed open (%s); resuming feed", e)
        return True


def _job_ontology_guard(job: dict) -> dict | None:
    """Refuse to feed a job into an ontology it does not belong to.

    Feeding writes into whichever ontology is ACTIVE. Before jobs recorded
    their ontology, a job resumed (or still running) after the active
    ontology was switched poured its claims into the wrong library: 536
    ICD-11 commits landed in Tractatus on 2026-07-13. Returns None when the
    job is bound to the active ontology, else a fatal-shaped dict; the
    caller pauses the job. An unbound (legacy) job never feeds until the
    user binds it explicitly (remedy "bind_to_active")."""
    bound = job.get("ontology")
    active = _get_registry().active_name()
    if bound == active:
        return None
    if bound is None:
        return {"fatal": "job_unbound", "error": (
            f"job {job['job_id']} is not bound to an ontology (it predates "
            f"job-ontology binding), so it will not feed into the active "
            f"ontology {active!r} without confirmation. Bind it to the "
            f"ontology its claims belong to, then resume.")}
    return {"fatal": "ontology_mismatch", "error": (
        f"job {job['job_id']} belongs to ontology {bound!r} but {active!r} is "
        f"active; refusing to write its claims into {active!r}. Activate "
        f"{bound!r} and resume.")}


def _running_feeds_blocking_activation(name: str) -> list[dict]:
    """Running feed jobs that switching the active ontology to ``name``
    would affect (any running job, unless ``name`` is already active)."""
    try:
        if _get_registry().active_name() == name:
            return []
    except Exception:  # noqa: BLE001
        pass
    out = []
    for jid in job_runner.running_job_ids():
        try:
            j = jobs_store.load_job(jid)
            out.append({"job_id": jid, "name": j.get("name"),
                        "ontology": j.get("ontology")})
        except FileNotFoundError:
            continue
    return out


def _activate_ontology(name: str) -> tuple[str, str]:
    """Activate ``name`` under _lock and git-record the switch. Raises
    KeyError (OntologyNotFoundError) for an unknown name."""
    if scope.current() is not None:
        # Logged-in caller: per-user active (session), never the global file.
        from flask import has_request_context, session as _flask_session
        reg = _get_registry()
        if name not in reg.list_names():
            raise OntologyNotFoundError(name)
        previous = reg.active_name()
        if has_request_context():
            _flask_session["active_ontology"] = name
        scope.active_override.set(name)
        return name, previous
    with _lock:
        reg = _get_registry()
        new_active, previous = reg.activate(name)
        if new_active != previous:
            active_file = _library_root().parent / "active.txt"
            _scoped_git_commit(
                [active_file],
                f"Activate ontology {new_active} (was {previous})",
            )
    return new_active, previous


def _job_scope(job: dict) -> scope.Scope:
    """The scope a job runs in: its owner's library and key.

    Raises LookupError for a guest job whose guest has been purged."""
    owner = job.get("owner") or {}
    if owner.get("kind") == scope.GUEST:
        from . import guest_store
        reg, key = guest_store.registry_and_key(owner.get("user_id"))
        return scope.Scope(scope.GUEST, owner.get("user_id"), reg, key)
    return scope.Scope(scope.MEMBER, owner.get("user_id"))


def _bind_job_scope(job: dict):
    """Bind the current thread to ``job``'s scope with its bound ontology
    active. Returns tokens for scope.unbind."""
    return scope.bind(_job_scope(job), job.get("ontology"))


def _feed_one_core(job_id: str, auto_accept: bool = True) -> dict:
    """Feed one claim of ``job_id`` inside the job's own scope.

    Each job writes only into the ontology it is bound to, in its owner's
    library, whatever any user (or another job) has active -- this is what
    lets two members feed different ontologies at the same time."""
    job = jobs_store.load_job(job_id)
    try:
        tokens = _bind_job_scope(job)
    except LookupError as e:
        jobs_store.set_job_status(job_id, "paused")
        return {"fatal": "guest_expired", "error": str(e)}
    try:
        return _feed_one_core_scoped(job_id, auto_accept)
    finally:
        scope.unbind(tokens)


def _feed_one_core_scoped(job_id: str, auto_accept: bool = True) -> dict:
    """Feed the next pending+approved claim in the job.

    Runs /propose internally (not the HTTP route) so the full proposal
    and reasoner verdict are produced. If auto_accept is true and the
    verdict is 'consistent', it also commits. Either way, the claim's
    status is persisted to the job file before returning.

    Shared by the /feed_one route and the server-side job runner, so it
    returns plain dicts:
      {done: true} when no pending+approved claims remain,
      {fatal: ..., error: ...} when feeding must stop for good,
      {claim, proposal, committed, warnings, remaining} otherwise.

    Raises FileNotFoundError if the job does not exist.
    """
    if _active_is_finalized():
        reg = _get_registry()
        return {
            "fatal": "finalized",
            "error": (
                f"active ontology {reg.active_name()!r} is finalized; "
                f"writes are disabled."
            ),
        }

    job = jobs_store.load_job(job_id)
    session_id = job["session_id"]

    with _lock:
        # Ontology binding is checked under the same lock that activation
        # takes, so the active ontology cannot change between this check
        # and the commit below.
        wrong = _job_ontology_guard(jobs_store.load_job(job_id))
        if wrong is not None:
            jobs_store.set_job_status(job_id, "paused")
            log_event(session_id, "feed_refused_wrong_ontology",
                      {"job_id": job_id, **wrong})
            return wrong
        # Claim selection happens under the lock so a concurrent caller
        # (e.g. a stale browser tab still looping /feed_one alongside the
        # server-side runner) cannot grab the same claim.
        pending = jobs_store.next_pending(job_id, limit=1)
        if not pending:
            # Mandatory final pass (SPEC-bfo-agent-speed.md change 6): any
            # commit that skipped the per-claim full verify gets certified
            # here, before the job may be marked completed.
            final_fatal = _final_verify_before_complete(job_id, session_id)
            if final_fatal is not None:
                return final_fatal
            jobs_store.set_job_status(job_id, "completed")
            legal_outputs = _legal_on_complete(job_id)
            if legal_outputs:
                return {"done": True, "remaining": 0, "legal": legal_outputs}
            return {"done": True, "remaining": 0}
        claim = pending[0]

        # Per-claim phase timers (SPEC-bfo-agent-speed.md Step 0).
        timing.start_claim()
        t_claim = time.perf_counter()

        mgr = _get_manager()
        proposer = _get_proposer()
        from . import legal_drafting
        if legal_drafting.is_legal_claim(claim):
            _legal_prepare(mgr, claim)
        ctx = mgr.summary_for_proposer(utterance=claim["claim"])
        if legal_drafting.is_legal_claim(claim):
            # Spec 6.1: LOF kernel classes are reuse candidates for legal claims.
            from . import legal_kernel
            ctx["relevant_classes"] = list(ctx.get("relevant_classes") or []) + \
                legal_kernel.candidates()

        # Batch propose (SPEC-bfo-agent-speed.md change 5): a prepare pass
        # (app/batch_propose.py) may have already run this claim through the
        # LLM against a context snapshot. Consume the stored proposal instead
        # of calling the API inline -- keeping the stored proposal_id for
        # determinism -- and clear it (consume-once) in the same write that
        # records the claim's outcome below. The gate + commit path is
        # untouched, and any gate resample still re-proposes live.
        proposal = None
        used_stored_proposal = False
        # Legal claims always propose live: the batch prepare pass builds
        # philosophy-style prompts (no verbatim quote, no legal rules).
        from . import legal_drafting
        legal_claim = legal_drafting.is_legal_claim(claim)
        legal_rules = _proposer_extra_rules(claim)
        pre = (claim.get("proposal")
               if config.BATCH_PROPOSE_ENABLED and not legal_claim else None)
        if pre:
            try:
                with timing.phase("propose"):  # near-zero; keeps the key
                    data = dict(pre)
                    data["session_id"] = session_id
                    data.setdefault("utterance", claim["claim"])
                    proposal = Proposal.model_validate(data)
                used_stored_proposal = True
            except Exception as e:
                # Malformed stored proposal: fall back to live propose.
                log_event(session_id, "batch_proposal_invalid",
                          {"error": str(e), "job_id": job_id,
                           "claim_id": claim["id"]})
                proposal = None

        if proposal is None:
            try:
                with timing.phase("propose"):
                    proposal = proposer.propose(
                        utterance=legal_drafting.proposer_utterance(claim),
                        session_id=session_id,
                        working_classes=ctx["working_classes"],
                        known_individuals=ctx["known_individuals"],
                        relevant_classes=ctx.get("relevant_classes"),
                        extra_rules=legal_rules,
                    )
            except Exception as e:
                jobs_store.update_claim_status(
                    job_id, claim["id"], "error", verdict="error"
                )
                log_event(session_id, "propose_error",
                          {"utterance": claim["claim"], "error": str(e),
                           "job_id": job_id, "claim_id": claim["id"]})
                _emit_claim_timing(session_id, job_id, claim["id"], None,
                                   "error", False, None, mgr, t_claim)
                remaining = _count_pending(job_id)
                return {
                    "claim": claim,
                    "proposal": None,
                    "error": str(e),
                    "committed": False,
                    "remaining": remaining,
                }

        # Extraction fidelity (fidelity-mode-spec.md): in faithful mode the
        # ontology must stay true to the text including its errors -- clashes
        # are flagged and committed as-asserted, with the ledgered clash
        # axioms excluded from dry-runs so each claim is judged on its own
        # merits (FM-9).
        faithful = _active_fidelity() == "faithful"
        exclusions = (
            ledger_mod.exclusion_triples(mgr.working_path) if faithful else None
        )

        # SPEC-legal-drafting.md 4.2: legal checks before the reasoner. A
        # claim whose quote is unverified (or, curated, an unscoped
        # definition) goes to needs_review for a person; other findings are
        # repaired (curated) or recorded as evidence (faithful).
        legal_notes: list[str] = []
        if legal_claim:
            rejecting, legal_notes = _legal_pass(
                proposal, claim, mgr, faithful, session_id, job_id)
            if rejecting:
                reason = "; ".join(f"{f['check']}: {f['detail']}" for f in rejecting)
                jobs_store.update_claim_status(
                    job_id, claim["id"], "needs_review",
                    proposal_id=proposal.proposal_id,
                    verdict="legal:" + rejecting[0]["check"])
                _emit_claim_timing(session_id, job_id, claim["id"], None,
                                   "needs_review", False, None, mgr, t_claim)
                return {
                    "claim": claim,
                    "proposal": proposal.model_dump(),
                    "committed": False,
                    "warnings": [f"legal-check rejected the claim: {reason}"],
                    "remaining": _count_pending(job_id),
                }

        # Coherence gate under the configured policy. This is the
        # load-bearing check: it may rewrite the proposal (repair/resample)
        # before it becomes eligible to commit, and it catches the
        # consistent-but-incoherent straddles the legacy check missed.
        gate_run = None
        if config.ENABLE_COHERENCE_GATE:
            with timing.phase("gate_total"):
                run = _run_coherence_gate(
                    proposal, mgr, proposer, ctx, session_id,
                    context={"job_id": job_id, "claim_id": claim["id"],
                             "proposal_id": proposal.proposal_id},
                    faithful=faithful, exclude_axioms=exclusions,
                    extra_rules=legal_rules,
                )
            gate_run = run
            if legal_claim and run.proposal is not proposal:
                # A gate resample is a new proposal: hold it to the same
                # legal discipline. Rejection is decided once, above.
                _, more = _legal_pass(run.proposal, claim, mgr, faithful,
                                      session_id, job_id)
                legal_notes += more
            proposal = run.proposal
            gate_accepted = run.outcome in (GateOutcome.ACCEPT,
                                            GateOutcome.FLAG)
            if run.outcome == GateOutcome.ACCEPT:
                verdict = "consistent"
            elif run.outcome == GateOutcome.FLAG:
                verdict = "flagged"
            else:
                verdict = "inconsistent"
            proposal.reasoner_verdict = verdict
            proposal.reasoner_detail = run.result.reason or run.result.justification
        else:
            try:
                with timing.phase("gate_total"):
                    ok, detail = mgr.check_consistency_dry_run(proposal)
                proposal.reasoner_verdict = "consistent" if ok else "inconsistent"
                proposal.reasoner_detail = detail
            except Exception as e:
                proposal.reasoner_verdict = "error"
                proposal.reasoner_detail = str(e)
            gate_accepted = proposal.reasoner_verdict == "consistent"
            verdict = proposal.reasoner_verdict

        _proposal_cache[proposal.proposal_id] = proposal
        propose_payload = {
            "proposal": proposal.model_dump(),
            "job_id": job_id,
            "claim_id": claim["id"],
        }
        if used_stored_proposal:
            propose_payload["proposal_source"] = "batch"
        log_event(session_id, "propose", propose_payload)

        committed = False
        warnings: list[str] = []

        if not gate_accepted:
            new_status = "inconsistent"
        elif auto_accept:
            try:
                # Faithful mode (FM-6): a gate FLAG already carries the
                # incoherence verdict, so skip the redundant post-commit
                # reasoner pass; an ACCEPTed claim is verified against the
                # coherent view so only NEW incoherence is reported.
                flagged = gate_run is not None and \
                    gate_run.outcome == GateOutcome.FLAG
                # SPEC-bfo-agent-speed.md change 6: with VERIFY_EVERY_COMMIT
                # off, the per-claim commit never runs the full-graph verify;
                # the checkpoint/final-pass certificate covers it instead.
                # Default (on) keeps today's behavior exactly.
                with timing.phase("commit_total"):
                    warnings = mgr.commit_proposal(
                        proposal,
                        verify=(not flagged) if config.VERIFY_EVERY_COMMIT
                        else False,
                        faithful=faithful,
                        exclude_axioms=exclusions,
                    )
            except CommitCoherenceError as e:
                # commit-time backstop rolled the ontology back: the
                # proposal would have made the base incoherent. Treat it
                # exactly like a reasoner rejection, not an error.
                log_event(session_id, "commit_rolled_back", {
                    "proposal_id": proposal.proposal_id,
                    "reason": str(e),
                    "job_id": job_id,
                    "claim_id": claim["id"],
                })
                new_status = "inconsistent"
                verdict = "inconsistent"
            except Exception as e:
                log_event(session_id, "commit_error", {
                    "proposal_id": proposal.proposal_id,
                    "error": str(e),
                    "job_id": job_id,
                    "claim_id": claim["id"],
                })
                new_status = "error"
            else:
                if faithful:
                    entry_id = _ledger_faithful_commit(
                        mgr, proposal, gate_run, session_id,
                        {"session_id": session_id, "job_id": job_id,
                         "claim_id": claim["id"],
                         "source_text": legal_drafting.provenance_text(claim)},
                    )
                    if entry_id:
                        verdict = "flagged"
                        warnings = (warnings or []) + [
                            f"incoherence-flagged [{entry_id}]: committed "
                            f"as-asserted; see incoherence ledger"
                        ]
                if legal_claim:
                    legal_notes += _legal_after_commit(mgr, proposal, claim)
                warnings = (warnings or []) + legal_notes + _budget_and_kext_notes(
                    proposal, mgr
                )
                # FM-5: in faithful mode scaffolding is advisory -- the BFO
                # constraint a category requires becomes an open question,
                # never a committed axiom the text did not assert.
                if faithful:
                    scaffolded = []
                    directives = gate_mod.scaffolding_directives(proposal, mgr)
                    if directives:
                        for d in directives:
                            if d.get("question"):
                                proposal.open_questions.append(d["question"])
                        log_event(session_id, "scaffold_advisory", {
                            "directives": directives,
                            "job_id": job_id,
                            "claim_id": claim["id"],
                        })
                else:
                    with timing.phase("scaffolding"):
                        scaffolded = _apply_scaffolding(
                            proposal, mgr, session_id
                        )
                # Amortized save (change 7): nothing new reached disk on
                # this claim, so there is nothing for git to record; the
                # flush points commit the batched window instead.
                if config.SAVE_EVERY_COMMIT:
                    with timing.phase("git"):
                        git_commit_working_ontology(
                            session_id, proposal.proposal_id,
                            claim["claim"][:80]
                        )
                log_event(session_id, "commit", {
                    "proposal_id": proposal.proposal_id,
                    "decision": "accept",
                    "fidelity": "faithful" if faithful else "curated",
                    "warnings": warnings,
                    "scaffolded": scaffolded,
                    "proposal": proposal.model_dump(),
                    "job_id": job_id,
                    "claim_id": claim["id"],
                })
                _proposal_cache.pop(proposal.proposal_id, None)
                new_status = "committed"
                committed = True
        else:
            new_status = "needs_review"

        jobs_store.update_claim_status(
            job_id, claim["id"], new_status,
            proposal_id=proposal.proposal_id,
            verdict=verdict,
            clear_proposal=used_stored_proposal,
        )

        # Checkpointed full verification (SPEC-bfo-agent-speed.md change 6):
        # only when the per-claim full verify is off. Runs after the claim's
        # status is persisted so a failed checkpoint's suspect window is
        # bounded by claims actually recorded as committed.
        checkpoint_fatal = None
        if committed and not config.VERIFY_EVERY_COMMIT:
            checkpoint_fatal = _maybe_checkpoint_verify(
                job_id, claim, session_id, mgr, faithful, exclusions
            )

        _emit_claim_timing(
            session_id, job_id, claim["id"], proposal.proposal_id,
            verdict, committed,
            gate_run.attempts if gate_run is not None else None,
            mgr, t_claim,
        )

    if checkpoint_fatal is not None:
        # Curated checkpoint failure: the job was paused inside the lock;
        # the fatal shape stops job_runner._run and fires its notification.
        return checkpoint_fatal

    remaining = _count_pending(job_id)
    return {
        "claim": {**claim, "status": new_status,
                  "proposal_id": proposal.proposal_id,
                  "verdict": verdict},
        "proposal": proposal.model_dump(),
        "committed": committed,
        "warnings": warnings,
        "remaining": remaining,
    }


def create_app() -> Flask:
    app = Flask(
        __name__,
        static_folder=str(Path(__file__).resolve().parent.parent / "client"),
        static_url_path="/static",
    )
    CORS(app, origins=["*", "null"])

    @app.after_request
    def _cors_null_origin(response):
        # Browsers send Origin: null for file:// requests; * doesn't cover null
        if request.headers.get("Origin") == "null":
            response.headers["Access-Control-Allow-Origin"] = "null"
        return response

    @app.get("/")
    def serve_client():
        from flask import send_from_directory
        return send_from_directory(app.static_folder, "index.html")

    @app.get("/health")
    def health():
        try:
            name = _ontology_query_arg()
            try:
                mgr, resolved = _resolve_ontology_for_read(name)
            except KeyError:
                return _not_found_response(name)
            cache_stats = _proposer.stats() if _proposer is not None else None
            return jsonify({
                "status": "ok",
                "ontology": resolved,
                "stats": mgr.stats(),
                "prompt_cache": cache_stats,
            })
        except Exception as e:
            return jsonify({"status": "error", "error": str(e)}), 500

    @app.get("/ontologies")
    def list_ontologies():
        """Phase 2 preview: read-only listing of the ontology library.

        Added in phase 2 so that post-migration we can inspect the registry
        state via curl. UI integration arrives in phase 5.
        """
        try:
            reg = _get_registry()
            return jsonify({
                "active": reg.active_name(),
                "ontologies": reg.list_ontologies(),
            })
        except Exception as e:
            return jsonify({"status": "error", "error": str(e)}), 500

    # ------------------------------------------------------------------
    # Phase 4: lifecycle endpoints (create, activate, finalize, delete)
    # ------------------------------------------------------------------

    @app.post("/ontologies")
    def create_ontology():
        """Create a new ontology in the library.

        Body: {
          "name": "Peirce_categorial",         # required
          "description": "...",                 # required
          "source_text": "...",                 # optional
          "author": "...",                      # optional
          "clone_seeds_from": "SOoL_v1"         # optional; default bare BFO 2020
        }

        Does NOT activate. Use /ontologies/<name>/activate separately.
        """
        try:
            body = request.get_json(force=True) or {}
            name = (body.get("name") or "").strip()
            description = (body.get("description") or "").strip()
            if not name:
                return jsonify({"error": "name required"}), 400
            if not description:
                return jsonify({"error": "description required"}), 400

            with _lock:
                reg = _get_registry()
                try:
                    manifest = reg.create(
                        name=name,
                        description=description,
                        source_text=body.get("source_text"),
                        author=body.get("author"),
                        clone_seeds_from=body.get("clone_seeds_from"),
                    )
                except ValueError as e:
                    return jsonify({"error": str(e)}), 400
                except KeyError as e:
                    return jsonify({"error": f"not found: {e}"}), 404

                lib_entry = _library_root() / name
                _scoped_git_commit(
                    [lib_entry],
                    f"Create ontology {name}",
                )

            return jsonify({
                "name": name,
                "manifest": manifest,
                "status": "created",
            }), 201
        except Exception as e:
            return jsonify({"status": "error", "error": str(e)}), 500

    @app.post("/ontologies/<name>/activate")
    def activate_ontology(name):
        """Make <name> the active writable ontology.

        Refused (409) while any feed runner is alive: feeding writes into
        the active ontology, so switching mid-run would redirect a job's
        claims (checked before taking _lock, which a long self-heal can hold
        for many minutes)."""
        try:
            # Logged-in callers switch only their own active ontology, and
            # every feed writes to its own bound ontology, so a running feed
            # never blocks them.
            busy = ([] if scope.current() is not None
                    else _running_feeds_blocking_activation(name))
            if busy:
                return jsonify({
                    "error": "a feed is running; pause it before switching "
                             "the active ontology",
                    "running_jobs": busy,
                }), 409
            try:
                new_active, previous = _activate_ontology(name)
            except KeyError:
                return _not_found_response(name)

            return jsonify({
                "active": new_active,
                "previous_active": previous,
            })
        except Exception as e:
            return jsonify({"status": "error", "error": str(e)}), 500

    @app.post("/ontologies/<name>/finalize")
    def finalize_ontology(name):
        """Mark <name> as finalized (read-only). Idempotent."""
        try:
            with _lock:
                reg = _get_registry()
                try:
                    manifest = reg.finalize(name)
                except KeyError:
                    return _not_found_response(name)
                except FinalizeVerificationError as e:
                    # SPEC-bfo-agent-speed.md change 6: unverified commits
                    # failed the fresh full-graph certificate; refuse to
                    # freeze an uncertified artifact.
                    return jsonify({
                        "status": "error",
                        "error": str(e),
                        "report": e.report,
                    }), 409

                manifest_path = _library_root() / name / "manifest.json"
                _scoped_git_commit(
                    [manifest_path],
                    f"Finalize ontology {name}",
                )

            return jsonify({
                "name": name,
                "manifest": manifest,
                "status": "finalized",
            })
        except Exception as e:
            return jsonify({"status": "error", "error": str(e)}), 500

    @app.get("/ontologies/<name>/download")
    def download_ontology(name):
        """Download an ontology's OWL file as an attachment.

        Works for any library ontology, finalized or not; the finalized flow
        is finalize -> download. Bytes are read under the write lock so a
        concurrent commit can't hand back a half-written file.
        """
        try:
            reg = _get_registry()
            try:
                mgr = reg.get(name)
            except KeyError:
                return _not_found_response(name)
            if not mgr.working_path.exists():
                return jsonify({"error": f"no OWL file on disk for '{name}'"}), 404
            with _lock:
                data = mgr.working_path.read_bytes()
            resp = app.response_class(data, mimetype="application/rdf+xml")
            resp.headers["Content-Disposition"] = (
                f'attachment; filename="{name}.owl"'
            )
            return resp
        except Exception as e:
            return jsonify({"status": "error", "error": str(e)}), 500

    @app.get("/ontologies/<name>/incoherence")
    def ontology_incoherence(name):
        """Incoherence-findings report (fidelity-mode-spec.md FM-11).

        Renders the ledger: findings about the extracted TEXT (the ontology
        faithfully represents it; these claims are jointly incoherent under
        BFO), each with provenance back to the source passage. Empty for
        curated ontologies.
        """
        try:
            reg = _get_registry()
            try:
                mgr = reg.get(name)
            except KeyError:
                return _not_found_response(name)
            entries = ledger_mod.read_all(mgr.working_path)
            return jsonify({
                "ontology": name,
                "fidelity": reg.fidelity(name),
                "framing": (
                    "The ontology faithfully represents its source text; "
                    "each finding below is evidence that claims OF THE TEXT "
                    "are jointly inconsistent or incoherent under BFO."
                ),
                "count": len(entries),
                "entries": entries,
            })
        except Exception as e:
            return jsonify({"status": "error", "error": str(e)}), 500

    @app.get("/ontologies/<name>/draft-report")
    def ontology_draft_report(name):
        """Latest legal draft report (SPEC-legal-drafting.md section 7).
        ?format=md returns the markdown; default JSON."""
        try:
            try:
                mgr = _get_registry().get(name)
            except KeyError:
                return _not_found_response(name)
            onto_dir = Path(mgr.working_path).resolve().parent
            fmt = request.args.get("format", "json")
            path = onto_dir / ("draft-report.md" if fmt == "md" else "draft-report.json")
            if not path.exists():
                return jsonify({"ontology": name, "status": "no_report",
                                "detail": "no legal draft report yet; it is written when a "
                                          "job with legal claims completes"}), 404
            if fmt == "md":
                return path.read_text(encoding="utf-8"), 200, {
                    "Content-Type": "text/markdown; charset=utf-8"}
            return jsonify(json.loads(path.read_text(encoding="utf-8")))
        except Exception as e:
            return jsonify({"status": "error", "error": str(e)}), 500

    @app.post("/ontologies/<name>/draft-report")
    def ontology_draft_report_build(name):
        """Rebuild the draft report and the finished release copy for the
        ACTIVE ontology from a job's claims. Body: {job_id}."""
        body = request.get_json(force=True) or {}
        job_id = body.get("job_id")
        if not job_id:
            return jsonify({"error": "job_id required"}), 400
        reg = _get_registry()
        if reg.active_name() != name:
            return jsonify({"error": f"{name!r} is not the active ontology"}), 409
        try:
            job = jobs_store.load_job(job_id)
        except FileNotFoundError:
            return jsonify({"error": f"job {job_id} not found"}), 404
        with _lock:
            try:
                return jsonify(_legal_build_outputs(job, _get_manager()))
            except Exception as e:
                return jsonify({"status": "error", "error": str(e)}), 500

    @app.get("/ontologies/<name>/fol_audit")
    def ontology_fol_audit(name):
        """Latest FOL audit record for an ontology (fol-gate-spec.md R-1/R-2).

        Read-only: reports the most recent Prover9/Mace4 audit; POST-free by
        design -- audits run at end-of-job or via the CLI, never from here.
        """
        try:
            reg = _get_registry()
            try:
                mgr = reg.get(name)
            except KeyError:
                return _not_found_response(name)
            from . import fol_gate

            record = fol_gate.latest_record(mgr.working_path)
            if record is None:
                return jsonify({
                    "ontology": name,
                    "status": "no_audit",
                    "detail": "no FOL audit has been run for this ontology",
                    "enabled": config.FOL_GATE_ENABLED,
                    "binaries_available": fol_gate.binaries_available(),
                }), 404
            return jsonify({"ontology": name, "record": record})
        except Exception as e:
            return jsonify({"status": "error", "error": str(e)}), 500

    @app.post("/ontologies/preview-import")
    def preview_import_ontology():
        """Inspect an uploaded OWL file. Does NOT commit."""
        try:
            if "file" not in request.files:
                return jsonify({"error": "missing file upload"}), 400
            uploaded = request.files["file"]
            if not uploaded.filename:
                return jsonify({"error": "empty filename"}), 400

            import tempfile
            from pathlib import Path as _Path
            with tempfile.NamedTemporaryFile(
                suffix=_Path(uploaded.filename).suffix or ".owl",
                delete=False,
            ) as tmp:
                uploaded.save(tmp.name)
                tmp_path = _Path(tmp.name)

            try:
                reg = _get_registry()
                report = reg.preview_owl(tmp_path)
                return jsonify(report)
            finally:
                try:
                    tmp_path.unlink()
                except Exception:
                    pass
        except Exception as e:
            return jsonify({"status": "error", "error": str(e)}), 500

    @app.post("/ontologies/import")
    def import_ontology():
        """Import an OWL file as a new library entry."""
        try:
            if "file" not in request.files:
                return jsonify({"error": "missing file upload"}), 400
            uploaded = request.files["file"]
            if not uploaded.filename:
                return jsonify({"error": "empty filename"}), 400

            name = (request.form.get("name") or "").strip()
            description = (request.form.get("description") or "").strip()
            if not name:
                return jsonify({"error": "name required"}), 400
            if not description:
                return jsonify({"error": "description required"}), 400

            import tempfile
            from pathlib import Path as _Path
            with tempfile.NamedTemporaryFile(
                suffix=_Path(uploaded.filename).suffix or ".owl",
                delete=False,
            ) as tmp:
                uploaded.save(tmp.name)
                tmp_path = _Path(tmp.name)

            try:
                with _lock:
                    reg = _get_registry()
                    try:
                        manifest = reg.import_from_file(
                            file_path=tmp_path,
                            name=name,
                            description=description,
                            source_text=request.form.get("source_text") or None,
                            author=request.form.get("author") or None,
                            clone_seeds_from=request.form.get("clone_seeds_from") or None,
                        )
                    except ValueError as e:
                        return jsonify({"error": str(e)}), 400
                    except KeyError as e:
                        return jsonify({"error": f"not found: {e}"}), 404

                    lib_entry = _library_root() / name
                    _scoped_git_commit(
                        [lib_entry],
                        f"Import ontology {name} (from {uploaded.filename})",
                    )

                return jsonify({
                    "name": name,
                    "manifest": manifest,
                    "status": "imported",
                }), 201
            finally:
                try:
                    tmp_path.unlink()
                except Exception:
                    pass
        except Exception as e:
            return jsonify({"status": "error", "error": str(e)}), 500


    @app.delete("/ontologies/<name>")
    def delete_ontology(name):
        """Delete a non-active, non-finalized ontology."""
        try:
            with _lock:
                reg = _get_registry()
                try:
                    reg.delete(name)
                except KeyError:
                    return _not_found_response(name)
                except ValueError as e:
                    return jsonify({"error": str(e)}), 409

                _scoped_git_commit(
                    [_library_root()],
                    f"Delete ontology {name}",
                )

            return ("", 204)
        except Exception as e:
            return jsonify({"status": "error", "error": str(e)}), 500

    # All endpoints below are copied verbatim from pre-phase-2. They
    # reference _get_manager(), which now routes through the registry.

    @app.post("/propose")
    def propose():
        # Phase 3: refuse writes against a finalized ontology.
        if _active_is_finalized():
            return _finalized_guard_response()
        try:
            body = ProposeRequest(**request.get_json(force=True))
        except ValidationError as e:
            return jsonify({"error": e.errors()}), 400

        session_id = body.session_id or f"sess_{uuid4().hex[:12]}"

        with _lock:
            mgr = _get_manager()
            proposer = _get_proposer()
            ctx = mgr.summary_for_proposer(utterance=body.utterance)

            try:
                proposal = proposer.propose(
                    utterance=body.utterance,
                    session_id=session_id,
                    working_classes=ctx["working_classes"],
                    known_individuals=ctx["known_individuals"],
                    relevant_classes=ctx.get("relevant_classes"),
                    extra_rules=_proposer_extra_rules(),
                )
            except Exception as e:
                log_event(
                    session_id,
                    "propose_error",
                    {"utterance": body.utterance, "error": str(e)},
                )
                return jsonify({"error": f"Proposer error: {e}"}), 500

            # Coherence gate (lint + reasoner). Reports the verdict for human
            # review; it does not auto-resample on the interactive path.
            if config.ENABLE_COHERENCE_GATE:
                chain_findings: list = []
                try:
                    result = gate_client.evaluate(
                        proposal, mgr,
                        run_reasoner=config.GATE_RUN_REASONER,
                        run_construction=config.ENABLE_CONSTRUCTION_LINTER,
                        strict_closed_vocab=config.STRICT_CLOSED_VOCAB,
                        chain_active=_chain_active(mgr),
                        findings_out=chain_findings,
                    )
                    _record_chain_findings(mgr, chain_findings)
                    proposal.gate_outcome = result.outcome.value
                    proposal.gate_tier = result.tier.value
                    proposal.gate_reason = result.reason or None
                    proposal.reasoner_verdict = (
                        "consistent" if result.accepted else "inconsistent"
                    )
                    proposal.reasoner_detail = (
                        result.reason or result.justification or "coherent"
                    )
                    log_gate_events(
                        session_id, [result.to_dict()],
                        context={"endpoint": "propose",
                                 "proposal_id": proposal.proposal_id},
                    )
                except Exception as e:
                    proposal.reasoner_verdict = "error"
                    proposal.reasoner_detail = str(e)
            else:
                try:
                    ok, detail = mgr.check_consistency_dry_run(proposal)
                    proposal.reasoner_verdict = "consistent" if ok else "inconsistent"
                    proposal.reasoner_detail = detail
                except Exception as e:
                    proposal.reasoner_verdict = "error"
                    proposal.reasoner_detail = str(e)

            _proposal_cache[proposal.proposal_id] = proposal
            log_event(
                session_id,
                "propose",
                {"proposal": proposal.model_dump()},
            )

        return jsonify(proposal.model_dump())

    @app.post("/commit")
    def commit():
        # Phase 3: refuse writes against a finalized ontology.
        if _active_is_finalized():
            return _finalized_guard_response()
        try:
            body = CommitRequest(**request.get_json(force=True))
        except ValidationError as e:
            return jsonify({"error": e.errors()}), 400

        with _lock:
            mgr = _get_manager()

            if body.user_decision == "reject":
                log_event(
                    body.session_id,
                    "reject",
                    {
                        "proposal_id": body.proposal_id,
                        "user_notes": body.user_notes,
                        "proposal": body.proposal.model_dump(),
                    },
                )
                _proposal_cache.pop(body.proposal_id, None)
                return jsonify({"status": "rejected"})

            faithful = _active_fidelity() == "faithful"
            exclusions = (
                ledger_mod.exclusion_triples(mgr.working_path)
                if faithful else None
            )
            flag_result = None

            # Defensive gate: a user-edited proposal must not bypass coherence.
            if config.ENABLE_COHERENCE_GATE:
                chain_findings: list = []
                try:
                    result = gate_client.evaluate(
                        body.proposal, mgr,
                        run_reasoner=config.GATE_RUN_REASONER,
                        run_construction=config.ENABLE_CONSTRUCTION_LINTER,
                        strict_closed_vocab=config.STRICT_CLOSED_VOCAB,
                        exclude_axioms=exclusions,
                        chain_active=_chain_active(mgr),
                        findings_out=chain_findings,
                    )
                    _record_chain_findings(mgr, chain_findings)
                except Exception as e:
                    result = None
                    log_event(body.session_id, "gate_error",
                              {"proposal_id": body.proposal_id, "error": str(e)})
                if result is not None:
                    log_gate_events(
                        body.session_id, [result.to_dict()],
                        context={"endpoint": "commit",
                                 "proposal_id": body.proposal_id},
                    )
                    if not result.accepted:
                        # FM-4: in faithful mode a lint/reasoner clash is
                        # evidence about the text, not grounds to refuse the
                        # commit. Construction violations still reject -- a
                        # malformed rendering is the proposer's error.
                        if faithful and result.tier in (
                            gate_mod.GateTier.LINT, gate_mod.GateTier.REASONER
                        ):
                            flag_result = result
                        else:
                            log_event(body.session_id, "gate_reject", {
                                "proposal_id": body.proposal_id,
                                "reason": result.reason,
                                "tier": result.tier.value,
                            })
                            return jsonify({
                                "status": "rejected_by_gate",
                                "tier": result.tier.value,
                                "reason": result.reason,
                                "justification": result.justification,
                                "unsat_classes": result.unsat_classes,
                            }), 409

            try:
                warnings = mgr.commit_proposal(
                    body.proposal,
                    verify=flag_result is None,
                    faithful=faithful,
                    exclude_axioms=exclusions,
                )
            except CommitCoherenceError as e:
                # backstop rolled the ontology back; the base is intact, so
                # report a rejection (like the gate does), not a server error
                log_event(
                    body.session_id,
                    "commit_rolled_back",
                    {"proposal_id": body.proposal_id, "reason": str(e)},
                )
                return jsonify({
                    "status": "rejected_by_commit_guard",
                    "reason": str(e),
                }), 409
            except Exception as e:
                log_event(
                    body.session_id,
                    "commit_error",
                    {"proposal_id": body.proposal_id, "error": str(e)},
                )
                return jsonify({"error": f"Commit error: {e}"}), 500

            if faithful:
                shim = None
                if flag_result is not None:
                    from types import SimpleNamespace
                    shim = SimpleNamespace(outcome=GateOutcome.FLAG,
                                           result=flag_result)
                entry_id = _ledger_faithful_commit(
                    mgr, body.proposal, shim, body.session_id,
                    {"session_id": body.session_id, "endpoint": "commit",
                     "source_text": body.proposal.utterance},
                )
                if entry_id:
                    warnings = (warnings or []) + [
                        f"incoherence-flagged [{entry_id}]: committed "
                        f"as-asserted; see incoherence ledger"
                    ]
            warnings = (warnings or []) + _budget_and_kext_notes(
                body.proposal, mgr
            )
            git_commit_working_ontology(
                body.session_id,
                body.proposal_id,
                body.proposal.utterance[:80],
            )
            log_event(
                body.session_id,
                "commit",
                {
                    "proposal_id": body.proposal_id,
                    "decision": body.user_decision,
                    "user_notes": body.user_notes,
                    "warnings": warnings,
                    "proposal": body.proposal.model_dump(),
                },
            )
            _proposal_cache.pop(body.proposal_id, None)

        return jsonify({"status": "committed", "warnings": warnings})

    @app.get("/graph")
    def graph():
        name = _ontology_query_arg()
        try:
            mgr, resolved = _resolve_ontology_for_read(name)
        except KeyError:
            return _not_found_response(name)
        return jsonify(
            {
                "ontology": resolved,
                "stats": mgr.stats(),
                # recent_commits is still global across all ontologies;
                # scoping per-ontology is deferred to phase 6.
                "recent_commits": recent_commits(10),
            }
        )

    @app.get("/graph/classes")
    def graph_classes():
        name = _ontology_query_arg()
        try:
            mgr, _ = _resolve_ontology_for_read(name)
        except KeyError:
            return _not_found_response(name)
        return jsonify(mgr.list_working_classes())

    @app.get("/graph/individuals")
    def graph_individuals():
        name = _ontology_query_arg()
        try:
            mgr, _ = _resolve_ontology_for_read(name)
        except KeyError:
            return _not_found_response(name)
        return jsonify(mgr.list_individuals())

    @app.get("/graph/triples")
    def graph_triples():
        name = _ontology_query_arg()
        try:
            mgr, _ = _resolve_ontology_for_read(name)
        except KeyError:
            return _not_found_response(name)
        iri = request.args.get("iri", "")
        if not iri:
            return jsonify({"error": "iri parameter required"}), 400
        return jsonify(mgr.get_class_triples(iri))

    @app.get("/graph/argmap")
    def graph_argmap():
        name = _ontology_query_arg()
        try:
            mgr, _ = _resolve_ontology_for_read(name)
        except KeyError:
            return _not_found_response(name)
        expand = request.args.get("expand")
        if expand:
            return jsonify(mgr.expand_argmap_node(expand))
        return jsonify(mgr.build_argmap_spine())

    @app.get("/graph/bfo")
    def graph_bfo():
        name = _ontology_query_arg()
        try:
            mgr, _ = _resolve_ontology_for_read(name)
        except KeyError:
            return _not_found_response(name)
        return jsonify(mgr.list_bfo_classes())

    @app.post("/query")
    def query():
        try:
            body = QueryRequest(**request.get_json(force=True))
        except ValidationError as e:
            return jsonify({"error": e.errors()}), 400

        session_id = body.session_id or f"sess_{uuid4().hex[:12]}"

        # Phase 3: /query can target a specific ontology via body.ontology.
        # Defaults to active if not given. Unknown name returns 404.
        try:
            mgr, resolved_ontology = _resolve_ontology_for_read(body.ontology)
        except KeyError:
            return _not_found_response(body.ontology)

        with _lock:
            proposer = _get_proposer()
            # For MVP we pass the full class/individual list as text context.
            # This will need a retrieval step when the graph grows.
            ctx_parts = []
            ctx_parts.append("WORKING CLASSES:")
            for c in mgr.list_working_classes():
                ctx_parts.append(
                    f"- {c['iri']} (label: {c['label']}, parents: {c['parents']})"
                )
            ctx_parts.append("\nINDIVIDUALS:")
            for i in mgr.list_individuals():
                ctx_parts.append(
                    f"- {i['iri']} (label: {i['label']}, types: {i['types']})"
                )
            graph_ctx = "\n".join(ctx_parts)

            try:
                raw = proposer.answer_grounded(body.question, graph_ctx)
            except Exception as e:
                # Degrade gracefully: return an ungrounded response rather
                # than a 500 so eval harnesses can continue past bad LLM
                # output (e.g. malformed or truncated JSON).
                log_event(session_id, "query_error",
                          {"question": body.question, "error": str(e)})
                resp = QueryResponse(
                    question=body.question,
                    answer=f"[query error] {e}",
                    grounded=False,
                    referenced_iris=[],
                    missing_iris=[],
                )
                return jsonify(resp.model_dump())

            referenced = raw.get("referenced_iris", [])
            missing = [iri for iri in referenced if not mgr.iri_exists(iri)]
            # Grounded iff the answer cites at least one IRI AND every
            # cited IRI resolves in the graph. Empty referenced means the
            # answer is narrative-only (typically a refusal), which is
            # correctly scored as not-grounded regardless of Claude's
            # self-reported `grounded` flag (which is unreliable).
            grounded = bool(referenced) and len(missing) == 0

            resp = QueryResponse(
                question=body.question,
                answer=raw.get("answer", ""),
                grounded=grounded,
                referenced_iris=referenced,
                missing_iris=missing,
            )
            log_event(session_id, "query", resp.model_dump())

        return jsonify(resp.model_dump())

    @app.post("/extract/prepare")
    def extract_prepare():
        """Chunk raw text server-side. No LLM call.

        Body: {text, chunk_chars?, overlap?, section?, corpus_id?}
        Returns: {chunks: [str], n_chunks, section, total_chars,
                  extractors, retained_span?}

        `corpus_id` routes the text to one or both extractors and applies that
        corpus's front-matter trim. Omitting it keeps the historical behaviour:
        chunk everything, entity-relation extractor only.
        """
        from chainlab.corpora.routing import extractors_for

        body = request.get_json(force=True) or {}
        text = body.get("text", "")
        if not text or not text.strip():
            return jsonify({"error": "empty text"}), 400
        chunk_chars = int(body.get("chunk_chars", 8000))
        overlap = int(body.get("overlap", 400))
        section = body.get("section", "")
        corpus_id = (body.get("corpus_id") or "").strip().lower()

        total_chars = len(text)
        retained_span = None
        if corpus_id == "frcp":
            # Roughly the first third of FRCP is committee roster, foreword,
            # historical note and table of contents, which cost a model call per
            # chunk to correctly return nothing.
            from chainlab.corpora.legal_frcp import preprocess_frcp

            text, span = preprocess_frcp(text)
            retained_span = span.to_dict()

        # SPEC-legal-drafting.md 2.1: legal genres chunk on article
        # boundaries and carry the act and each chunk's starting locator.
        from . import grounding, legal_source
        # Blank or "auto": detect from the text, so an act pasted with the
        # Genre control at its default still gets the legal profile.
        genre = grounding.resolve_genre(body.get("genre"), text)
        legal_meta = {}
        if legal_source.is_legal_genre(genre):
            # Formex, Akoma Ntoso, JLT XML and EUR-Lex XHTML become
            # heading-preserving text; plain text passes through unchanged.
            text, source_format = legal_source.to_text(text)
            act_id = (body.get("act_id") or "").strip()
            act_title = (body.get("act_title") or "").strip()
            if not act_id:
                act_id, detected = legal_source.detect_act(text)
                act_title = act_title or detected
            pieces = legal_source.chunk_units(text, chunk_chars)
            chunks = [p["text"] for p in pieces]
            units = legal_source.split_units(text, act_id, act_title)
            legal_meta = {
                "genre": genre,
                "act_id": act_id,
                "act_title": act_title,
                "chunk_locators": [p["locator"] for p in pieces],
                "chunk_offsets": [p["offset"] for p in pieces],
                "n_units": len(units),
                "structured": legal_source.has_structure(units),
                "source_format": source_format,
                "cross_references": _cross_reference_audit(units, act_id),
            }
        else:
            chunks = chunk_text(text, chunk_chars, overlap)
            # SPEC-extraction-precision 4.5: heading-derived locators for
            # any genre ("chap_3/sec_3.2", "prop_IP8").
            try:
                from . import text_structure
                locs = text_structure.chunk_locators(text, chunks)
                if any(locs):
                    legal_meta = {"chunk_locators": locs}
            except Exception:
                log.exception("section locators failed")
        return jsonify(
            {
                **legal_meta,
                "genre": genre,
                "genre_detected": (body.get("genre") or "auto").strip().lower() == "auto",
                "chunks": chunks,
                "n_chunks": len(chunks),
                "section": section,
                "total_chars": total_chars,
                "corpus_id": corpus_id,
                "extractors": list(extractors_for(corpus_id)),
                "retained_span": retained_span,
            }
        )

    @app.post("/extract/chunk")
    def extract_chunk():
        """Run extraction on a single chunk.

        Not guarded on a finalized active ontology: extraction reads text and
        returns claims, and touches no ontology at all. What must not run
        against a finalized ontology is the write, and /propose and the feed
        loop refuse that on their own. Guarding here as well only stopped
        people reading a corpus while some unrelated ontology happened to be
        the active one.

        Body: {chunk, section?, chunk_index?, corpus_id?}
        Returns: {claims: [...], norm_tuples: [...], chunk_index, extractors}

        A corpus routed to the norm extractor gets both runs. Act-thick text
        needs both: FRCP is mostly deontic, but Rule 7(a)'s closed list of
        pleadings and Rule 54(a)'s definition of judgment are real ontological
        content that only the entity-relation extractor sees.
        """
        from chainlab.corpora.routing import ENTITY_RELATION, NORM, extractors_for

        body = request.get_json(force=True) or {}
        chunk = body.get("chunk", "")
        if not chunk:
            return jsonify({"error": "empty chunk"}), 400
        section = body.get("section", "")
        chunk_index = int(body.get("chunk_index", 0))
        corpus_id = (body.get("corpus_id") or "").strip().lower()
        routes = extractors_for(corpus_id)

        from . import grounding, legal_source
        genre = grounding.resolve_genre(body.get("genre"), chunk)
        claims = []
        rejected: list = []
        if ENTITY_RELATION in routes:
            try:
                extractor = _get_extractor()
                if legal_source.is_legal_genre(genre):
                    claims = extractor.extract_legal_chunk(
                        chunk, genre=genre,
                        act_id=(body.get("act_id") or "").strip(),
                        act_title=(body.get("act_title") or "").strip(),
                        locator=(body.get("locator") or "").strip(),
                        section=section, rejected_out=rejected)
                else:
                    claims = extractor.extract_chunk(chunk, section=section)
                    _locate_claims(claims, chunk, (body.get("locator") or "").strip())
                for c in claims + rejected:
                    c["chunk_index"] = chunk_index
            except Exception as e:
                log.exception("extraction failed for chunk %s", chunk_index)
                return jsonify({"error": f"extraction failed: {e}"}), 500

        norm_tuples = []
        norm_truncated = False
        if NORM in routes:
            try:
                extractor = _get_norm_extractor()
                tuples = extractor.extract_chunk(
                    chunk, corpus_id=corpus_id, chunk_index=chunk_index)
                norm_tuples = [t.model_dump(mode="json") for t in tuples]
                norm_truncated = bool(getattr(extractor, "last_truncated", False))
            except Exception as e:
                return jsonify({"error": f"norm extraction failed: {e}"}), 500

        return jsonify({
            "claims": claims,
            # Legal genres: claims dropped because the quote was not verbatim
            # (check paraphrase-provenance). Reported, never appended.
            "rejected_claims": rejected,
            "genre": genre,
            "norm_tuples": norm_tuples,
            "chunk_index": chunk_index,
            "extractors": list(routes),
            # True when the model ran out of output budget: the tuples returned
            # are real but the chunk may hold more.
            "norm_truncated": norm_truncated,
        })

    @app.post("/extract/kd3")
    def extract_kd3():
        """Run K-D3 over norm tuples collected across a whole corpus.

        Body: {norm_tuples: [...], corpus_id, run_id?}
        Returns: {summary, capacities, findings}

        Separate from /extract/chunk because a pathway for a capacity conferred
        in Rule 60(b) can be specified in Rule 60(c); the search is only sound
        once every chunk is in.
        """
        import uuid as _uuid

        from chainlab.detectors.stratum_d import detect_kd3
        from chainlab.model import NormTuple

        body = request.get_json(force=True) or {}
        corpus_id = (body.get("corpus_id") or "").strip().lower()
        raw = body.get("norm_tuples") or []
        if not raw:
            return jsonify({"error": "no norm tuples"}), 400

        try:
            tuples = [NormTuple(**t) for t in raw]
        except Exception as e:
            return jsonify({"error": f"bad norm tuple: {e}"}), 400

        run_id = body.get("run_id") or str(_uuid.uuid4())
        result = detect_kd3(tuples, corpus_id=corpus_id, run_id=run_id)
        return jsonify({
            "run_id": run_id,
            "summary": result.summary(),
            "capacities": [c.model_dump(mode="json") for c in result.capacities],
            "findings": [f.model_dump(mode="json") for f in result.findings],
        })

    # =================================================================
    # JOB endpoints: persistent, resumable extract + feed pipelines
    # =================================================================

    @app.get("/jobs")
    def jobs_list():
        from .auth import job_visible
        return jsonify([j for j in jobs_store.list_jobs() if job_visible(j)])

    @app.post("/jobs")
    def jobs_create():
        # Phase 3: refuse writes against a finalized ontology.
        if _active_is_finalized():
            return _finalized_guard_response()
        body = request.get_json(force=True) or {}
        name = (body.get("name") or "").strip()
        if not name:
            return jsonify({"error": "name required"}), 400
        meta = body.get("meta") or {}
        from .auth import owner_for_new_job
        job = jobs_store.create_job(name, meta=meta,
                                   ontology=_get_registry().active_name(),
                                   owner=owner_for_new_job())
        return jsonify(job)

    @app.get("/jobs/<job_id>")
    def jobs_get(job_id):
        try:
            return jsonify(jobs_store.load_job(job_id))
        except FileNotFoundError as e:
            return jsonify({"error": str(e)}), 404

    @app.delete("/jobs/<job_id>")
    def jobs_delete(job_id):
        # Never pull the file out from under a live runner (it crashes on
        # its next save); deleted jobs go to jobs/_trash/ (app/admin_jobs.py).
        from . import admin_jobs
        try:
            admin_jobs.delete(job_id)
        except admin_jobs.JobBusy:
            return jsonify({"error": "this job is still feeding: pause it and wait for the "
                                     "current claim to finish, then delete"}), 409
        except FileNotFoundError:
            return jsonify({"deleted": False})
        return jsonify({"deleted": True})

    from . import admin_jobs as _admin_jobs
    _admin_jobs.register(app)

    @app.get("/jobs/<job_id>/export")
    def jobs_export(job_id):
        """Download a job's extracted claims as a portable JSON envelope, so
        another deployment can import and feed them without re-extracting."""
        try:
            job = jobs_store.load_job(job_id)
        except FileNotFoundError as e:
            return jsonify({"error": str(e)}), 404
        envelope = job_transfer.build_export_envelope(job)
        data = json.dumps(envelope, indent=2, ensure_ascii=False).encode("utf-8")
        resp = app.response_class(data, mimetype="application/json")
        resp.headers["Content-Disposition"] = (
            f'attachment; filename="{job_transfer.export_filename(job)}"'
        )
        return resp

    @app.post("/jobs/import")
    def jobs_import():
        """Create a new, feedable job from an exported claims envelope. Claims
        arrive reset to pending (append_claims re-inits feed state), so the
        expensive feed runs here while extraction happened elsewhere."""
        # Phase 3: refuse writes against a finalized ontology.
        if _active_is_finalized():
            return _finalized_guard_response()
        payload = request.get_json(force=True, silent=True)
        if payload is None:
            return jsonify({"error": "invalid or missing JSON body"}), 400
        try:
            name, meta, claims = job_transfer.parse_import_envelope(payload)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        from .auth import owner_for_new_job
        job = jobs_store.create_job(name, meta=meta,
                                   ontology=_get_registry().active_name(),
                                   owner=owner_for_new_job())
        job = jobs_store.append_claims(job["job_id"], claims)
        return jsonify(jobs_store._job_summary(job)), 201

    @app.post("/jobs/<job_id>/append_claims")
    def jobs_append_claims(job_id):
        # Phase 3: refuse writes against a finalized ontology.
        if _active_is_finalized():
            return _finalized_guard_response()
        """Append already-extracted claims to a job. Used after the client
        has run extract/prepare + extract/chunk on a chapter; can be called
        repeatedly to add more chapters to the same job."""
        body = request.get_json(force=True) or {}
        claims = body.get("claims") or []
        if not isinstance(claims, list):
            return jsonify({"error": "claims must be a list"}), 400
        try:
            job = jobs_store.append_claims(job_id, claims)
        except FileNotFoundError as e:
            return jsonify({"error": str(e)}), 404
        # Record the extraction genre (and source format) the claims were
        # read with, so a wrong auto-detection is visible on the job.
        genre = next((c.get("genre") for c in claims if isinstance(c, dict) and c.get("genre")), None)
        fmt = body.get("source_format")
        if genre or fmt:
            meta = job.setdefault("meta", {}) if isinstance(job.get("meta"), dict) else None
            if meta is None:
                job["meta"] = meta = {}
            changed = False
            if genre and meta.get("genre") != genre:
                meta["genre"], changed = genre, True
            if fmt and meta.get("source_format") != fmt:
                meta["source_format"], changed = fmt, True
            if changed:
                job = jobs_store.save_job(job)
        return jsonify(jobs_store._job_summary(job))

    @app.post("/extract/coverage")
    def extract_coverage():
        """Coverage pass (SPEC item 6): the sections and lettered paragraphs
        of the source that no extracted claim falls under, grouped into
        extraction batches the client re-prompts. Body: {text, locators,
        act_id?, genre?, chunk_chars?}."""
        from . import grounding, legal_source, provision_structure as ps
        body = request.get_json(force=True) or {}
        text = body.get("text") or ""
        locators = [l for l in (body.get("locators") or []) if isinstance(l, str)]
        if not text:
            return jsonify({"error": "text is required"}), 400
        genre = grounding.resolve_genre(body.get("genre"), text)
        if not legal_source.is_legal_genre(genre):
            return jsonify({"genre": genre, "gaps": [], "batches": []})
        text, _fmt = legal_source.to_text(text)
        quotes = [q for q in (body.get("quotes") or []) if isinstance(q, str)]
        gaps = ps.coverage_gaps(text, locators, act_id=(body.get("act_id") or ""), quotes=quotes)
        batches = ps.gap_batches(text, gaps, int(body.get("chunk_chars") or 8000))
        return jsonify({"genre": genre,
                        "gaps": [g["locator"] for g in gaps],
                        "batches": batches})

    @app.post("/jobs/<job_id>/prioritize")
    def jobs_prioritize(job_id):
        """Renumber pending claims in feed priority: definitions, then what
        the act establishes/confers/scopes, then norms, recitals last
        (jobs.prioritize_pending). Refused while the job is feeding."""
        if _active_is_finalized():
            return _finalized_guard_response()
        try:
            result = jobs_store.prioritize_pending(job_id)
            job = jobs_store.load_job(job_id)
        except FileNotFoundError as e:
            return jsonify({"error": str(e)}), 404
        except RuntimeError as e:
            return jsonify({"error": str(e)}), 409
        return jsonify({**jobs_store._job_summary(job), "prioritized": result})

    @app.post("/jobs/<job_id>/approve")
    def jobs_approve(job_id):
        # Phase 3: refuse writes against a finalized ontology.
        if _active_is_finalized():
            return _finalized_guard_response()
        """Bulk-set approval flags. Body: {approvals: {claim_id: bool, ...}}"""
        body = request.get_json(force=True) or {}
        approvals_raw = body.get("approvals") or {}
        try:
            approvals = {int(k): bool(v) for k, v in approvals_raw.items()}
        except (ValueError, TypeError):
            return jsonify({"error": "approvals keys must be integer claim ids"}), 400
        try:
            job = jobs_store.set_approval(job_id, approvals)
        except FileNotFoundError as e:
            return jsonify({"error": str(e)}), 404
        return jsonify(jobs_store._job_summary(job))

    @app.post("/jobs/<job_id>/feed_one")
    def jobs_feed_one(job_id):
        """Feed the next pending+approved claim in the job (single step).

        The browser no longer loops over this endpoint for long runs --
        POST /jobs/<id>/resume starts a server-side runner instead (see
        job_runner.py). This stays for one-off/manual stepping and for
        API compatibility.

        Body: {auto_accept?: bool}
        Returns: {claim, proposal, committed: bool, remaining: int}
                 or {done: true} if no pending+approved claims remain.
        """
        # Phase 3: refuse writes against a finalized ontology.
        if _active_is_finalized():
            return _finalized_guard_response()

        body = request.get_json(force=True) or {}
        auto_accept = bool(body.get("auto_accept", True))

        try:
            job = jobs_store.load_job(job_id)
        except FileNotFoundError as e:
            return jsonify({"error": str(e)}), 404

        # Respect paused state: caller should not ask us to feed a paused job
        if job.get("status") == "paused":
            return jsonify({"error": "job is paused; call /resume first"}), 409

        return jsonify(_feed_one_core(job_id, auto_accept))

    @app.post("/jobs/<job_id>/prepare_proposals")
    def jobs_prepare_proposals(job_id):
        """Kick a batch prepare pass (SPEC-bfo-agent-speed.md change 5):
        submit every pending+approved claim without a stored proposal to the
        Anthropic Message Batches API and persist the parsed proposals into
        the job file, so the feed consumes them instead of calling the API
        inline. Runs on a daemon thread; poll GET /jobs/<id> and read
        meta.batch_propose for progress. 409 while a batch is running."""
        # Phase 3: refuse writes against a finalized ontology.
        if _active_is_finalized():
            return _finalized_guard_response()
        try:
            job = jobs_store.load_job(job_id)
        except FileNotFoundError as e:
            return jsonify({"error": str(e)}), 404
        bp = (job.get("meta") or {}).get("batch_propose") or {}
        if bp.get("status") in ("submitted", "processing"):
            return jsonify({
                "error": "a proposal batch is already running for this job",
                "batch_propose": bp,
            }), 409

        # Anthropic-only module; imported lazily so the DGX fork (local LLM,
        # no Batches API) never loads it.
        from . import batch_propose

        def _run():
            try:
                batch_propose.prepare_job_proposals(job_id)
            except Exception:
                log.exception("prepare_proposals failed for job %s", job_id)

        threading.Thread(target=_run, daemon=True,
                         name=f"prepare-proposals-{job_id}").start()
        return jsonify({"started": True, "job_id": job_id})

    @app.post("/jobs/<job_id>/pause")
    def jobs_pause(job_id):
        """Pause feeding. The server-side runner notices between claims
        and stops; a claim already mid-proposal finishes first."""
        try:
            job = jobs_store.set_job_status(job_id, "paused")
        except FileNotFoundError as e:
            return jsonify({"error": str(e)}), 404
        out = jobs_store._job_summary(job)
        out["runner"] = job_runner.status(job_id)
        return jsonify(out)

    @app.post("/jobs/<job_id>/resume")
    def jobs_resume(job_id):
        """Mark the job feeding AND start the server-side runner, so the
        run keeps going after the browser tab closes. Idempotent while a
        runner is alive. Body: {auto_accept?: bool}"""
        if _active_is_finalized():
            return _finalized_guard_response()
        body = request.get_json(silent=True) or {}
        auto_accept = bool(body.get("auto_accept", True))
        try:
            job = jobs_store.load_job(job_id)
        except FileNotFoundError as e:
            return jsonify({"error": str(e)}), 404
        wrong = _job_ontology_guard(job)
        if wrong is not None:
            out = jobs_store._job_summary(job)
            out["error"] = wrong["error"]
            out["health"] = _job_health(job, job_runner.status(job_id))
            return jsonify(out), 409
        job = jobs_store.set_job_status(job_id, "feeding")
        try:
            # Amortized-save crash recovery (change 7): a manual resume
            # after a process death must not trust claim statuses beyond
            # the last on-disk save.
            _prepare_amortized_resume(job_id)
        except Exception:  # noqa: BLE001 — never brick resume
            log.exception("amortized-save resume preparation failed")
        runner = job_runner.start(job_id, _feed_one_core, auto_accept,
                                  on_complete=_fol_audit_on_complete,
                                  flush_fn=flush_working_ontology)
        out = jobs_store._job_summary(job)
        out["runner"] = runner
        return jsonify(out)

    @app.get("/jobs/<job_id>/progress")
    def jobs_progress(job_id):
        """Cheap progress snapshot for polling (UI or curl): job counts
        from disk plus the in-memory runner state and an ETA."""
        try:
            job = jobs_store.load_job(job_id)
        except FileNotFoundError as e:
            return jsonify({"error": str(e)}), 404
        out = jobs_store._job_summary(job)
        remaining = sum(1 for c in job["claims"]
                        if c["status"] == "pending" and c.get("approved"))
        out["remaining_approved"] = remaining
        runner = job_runner.status(job_id)
        out["runner"] = runner
        if runner and runner.get("avg_seconds_per_claim") and remaining:
            out["eta_seconds"] = int(
                remaining * runner["avg_seconds_per_claim"])
        out["health"] = _job_health(job, runner)
        return jsonify(out)

    @app.post("/jobs/<job_id>/remedy")
    def jobs_remedy(job_id):
        """Apply one of the remedies job_health offers for a stuck job.
        Body: {action, auto_accept?}. Actions:
          resume                 restart the runner (refused if the job does
                                 not belong to the active ontology)
          pause                  stop after the current step
          continue_faithful      switch the JOB's ontology to faithful
                                 fidelity (previous value kept in the
                                 manifest's ``fidelity_switches``) and resume;
                                 lock-free so it works mid self-heal
          bind_to_active         bind an unbound legacy job to the active
                                 ontology (explicit user confirmation)
          activate_job_ontology  make the job's own ontology active, resume
        """
        body = request.get_json(silent=True) or {}
        action = body.get("action")
        if action not in job_health.REMEDIES:
            return jsonify({"error": f"unknown action {action!r}; expected "
                            f"one of {sorted(job_health.REMEDIES)}"}), 400
        try:
            job = jobs_store.load_job(job_id)
        except FileNotFoundError as e:
            return jsonify({"error": str(e)}), 404
        reg = _get_registry()
        changed = None

        if action == "pause":
            jobs_store.set_job_status(job_id, "paused")
        elif action == "bind_to_active":
            if job.get("ontology") is not None:
                return jsonify({"error": f"job is already bound to "
                                f"{job['ontology']!r}"}), 409
            changed = {"ontology": reg.active_name()}
            jobs_store.bind_ontology(job_id, reg.active_name())
        elif action == "activate_job_ontology":
            target = job.get("ontology")
            if target is None:
                return jsonify({"error": "job is not bound to an "
                                "ontology"}), 409
            busy = [] if scope.current() is not None else [
                b for b in _running_feeds_blocking_activation(target)
                if b["job_id"] != job_id]
            if busy:
                return jsonify({"error": "another feed is running; pause it "
                                "first", "running_jobs": busy}), 409
            try:
                _, previous = _activate_ontology(target)
            except KeyError:
                return _not_found_response(target)
            changed = {"active": target, "previous_active": previous}
        elif action == "continue_faithful":
            target = job.get("ontology")
            if target is None:
                return jsonify({"error": "job is not bound to an "
                                "ontology; bind it first"}), 409
            previous = reg.fidelity(target)
            if previous != "faithful":
                switches = list(reg.manifest(target).get(
                    "fidelity_switches") or [])
                switches.append({"from": previous, "to": "faithful",
                                 "at": _utcnow_iso(), "job_id": job_id,
                                 "reason": "job_health remedy"})
                reg.set_manifest_fields(target, fidelity="faithful",
                                        fidelity_switches=switches)
                changed = {"ontology": target, "fidelity_from": previous}
        log_event(job.get("session_id"), "job_remedy",
                  {"job_id": job_id, "action": action, "changed": changed})

        if action != "pause":
            job = jobs_store.load_job(job_id)
            if _active_is_finalized():
                return _finalized_guard_response()
            wrong = _job_ontology_guard(job)
            if wrong is not None:
                out = jobs_store._job_summary(job)
                out["error"] = wrong["error"]
                out["health"] = _job_health(job, job_runner.status(job_id))
                return jsonify(out), 409
            if not (job_runner.status(job_id) or {}).get("running"):
                jobs_store.set_job_status(job_id, "feeding")
                try:
                    _prepare_amortized_resume(job_id)
                except Exception:  # noqa: BLE001 — never brick resume
                    log.exception("amortized-save resume preparation failed")
                job_runner.start(job_id, _feed_one_core,
                                 bool(body.get("auto_accept", True)),
                                 on_complete=_fol_audit_on_complete,
                                 flush_fn=flush_working_ontology)
        job = jobs_store.load_job(job_id)
        out = jobs_store._job_summary(job)
        runner = job_runner.status(job_id)
        out["runner"] = runner
        out["health"] = _job_health(job, runner)
        return jsonify(out)

    @app.get("/session/<session_id>")
    def session_log(session_id):
        return jsonify(load_session(session_id))

    @app.get("/jobs/<job_id>/stream")
    def jobs_stream(job_id):
        """Read-only Server-Sent Events tail of a job's live feed.

        Streams the per-claim trace by tailing the two on-disk logs the feed
        already writes -- the main session log and the coherence-gate log --
        so a browser panel can watch propose -> gate -> commit as it happens.
        Pure log tailing: never touches the feed/gate/runner hot path.
        """
        try:
            job = jobs_store.load_job(job_id)
        except FileNotFoundError as e:
            return jsonify({"error": str(e)}), 404
        session_id = job["session_id"]
        main_path = session_path(session_id)
        gate_path = gate_log_path(session_id)

        backlog_lines = 150
        max_tail_bytes = 1_000_000  # cap initial backlog read at ~1MB/file
        heartbeat_after = 15.0      # seconds of silence before a ping comment
        poll_interval = 0.5

        def _sse(obj) -> str:
            return f"data: {json.dumps(obj)}\n\n"

        def _tail_lines(path: Path) -> list[str]:
            """Last ~backlog_lines complete lines, reading at most the final
            ~max_tail_bytes so a huge log never loads whole into memory."""
            try:
                size = path.stat().st_size
            except OSError:
                return []
            start = max(0, size - max_tail_bytes)
            try:
                with path.open("rb") as f:
                    f.seek(start)
                    data = f.read()
            except OSError:
                return []
            if start > 0:
                # Drop the partial first line produced by the mid-file seek.
                nl = data.find(b"\n")
                data = data[nl + 1:] if nl != -1 else b""
            text = data.decode("utf-8", errors="replace")
            lines = [ln for ln in text.split("\n") if ln.strip()]
            return lines[-backlog_lines:]

        def _emit_line(src: str, line: str) -> str | None:
            try:
                record = json.loads(line)
            except (ValueError, TypeError):
                return None
            return _sse({"src": src, "event": record})

        def gen():
            try:
                yield f"event: hello\ndata: {json.dumps({'session_id': session_id, 'job_id': job_id})}\n\n"

                # Backlog: merge the tails of both files (best-effort file
                # order), so a freshly-opened panel shows recent context.
                for src, path in (("main", main_path), ("gate", gate_path)):
                    if path.exists():
                        for line in _tail_lines(path):
                            chunk = _emit_line(src, line)
                            if chunk:
                                yield chunk

                # Tail loop: track byte offsets and stream new complete lines.
                offsets: dict[str, int] = {}
                buffers: dict[str, bytes] = {"main": b"", "gate": b""}
                for src, path in (("main", main_path), ("gate", gate_path)):
                    try:
                        offsets[src] = path.stat().st_size
                    except OSError:
                        offsets[src] = 0

                last_data = time.monotonic()
                while True:
                    sent = False
                    for src, path in (("main", main_path), ("gate", gate_path)):
                        try:
                            size = path.stat().st_size
                        except OSError:
                            continue  # file not created yet -- keep polling
                        if size < offsets[src]:
                            # Truncated/rotated: restart from the top.
                            offsets[src] = 0
                            buffers[src] = b""
                        if size <= offsets[src]:
                            continue
                        try:
                            with path.open("rb") as f:
                                f.seek(offsets[src])
                                chunk = f.read()
                        except OSError:
                            continue
                        offsets[src] = size
                        buffers[src] += chunk
                        *complete, buffers[src] = buffers[src].split(b"\n")
                        for raw in complete:
                            line = raw.decode("utf-8", errors="replace")
                            if not line.strip():
                                continue
                            out = _emit_line(src, line)
                            if out:
                                yield out
                                sent = True

                    now = time.monotonic()
                    if sent:
                        last_data = now
                    elif now - last_data >= heartbeat_after:
                        yield ": ping\n\n"
                        last_data = now
                    time.sleep(poll_interval)
            except GeneratorExit:
                # Client disconnected -- stop cleanly, no spin, no raise.
                return
            except Exception as e:  # noqa: BLE001 -- a stream must not 500 mid-flight
                log.warning("jobs_stream generator error: %s", e)
                return

        return Response(
            gen(),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    # Runner threads bind to their job's scope (owner library + ontology).
    def _runner_scope_binder(job):
        return _bind_job_scope(job)   # LookupError for a purged guest
    job_runner.set_scope_binder(_runner_scope_binder)

    # Logins: members (shared library) and guests (own key, scratch library).
    from . import auth as _auth
    _auth.register(app)

    # A restart (deploy, crash, OOM) interrupts any server-side feed run.
    # Per-claim state is on disk, so pick those jobs up where they left off.
    if config.AUTORESUME_JOBS:
        try:
            resumed = job_runner.resume_incomplete(
                _feed_one_core, on_complete=_fol_audit_on_complete,
                resume_verify_fn=_resume_verify,
                flush_fn=flush_working_ontology)
            if resumed:
                print(f"[job_runner] auto-resumed feeding jobs: "
                      f"{', '.join(resumed)}")
        except Exception as e:
            print(f"[job_runner] auto-resume failed: {e}")

    # --- NFIP coverage coherence demonstrator ---------------------------------
    # Public surface: findings only (verdict + verbatim clause + plain English).
    # The coverage kernel, the clause typology, and the proof encodings are the
    # asset; they stay server-side and are never served to the browser.
    @app.get("/coverage")
    def coverage_page():
        from flask import send_from_directory
        return send_from_directory(app.static_folder, "coverage.html")

    @app.get("/coverage/findings")
    def coverage_findings():
        import json as _json
        path = Path(__file__).resolve().parent.parent / "nfip" / "findings.json"
        if not path.exists():
            return jsonify({"error": "findings not generated; "
                                     "run: python -m nfip.run_analysis"}), 404
        rep = _json.loads(path.read_text(encoding="utf-8"))
        meta = ("generated_utc", "form", "source", "domain_source", "reasoner",
                "fidelity", "finding_count")
        public = {k: rep.get(k) for k in meta}
        keep = ("id", "shape", "shape_name", "title", "verdict",
                "reasoner_evidence", "loss", "responsible_clauses",
                "plain_english")
        public["findings"] = [
            {k: f.get(k) for k in keep if k in f}
            for f in rep.get("findings", [])
        ]
        return jsonify(public)

    def _coverage_working_path(name: str):
        """Resolve a coverage-profile ontology's working.owl. Returns
        (path_str, error_response)."""
        reg = _get_registry()
        try:
            mgr = reg.get(name)
        except Exception:
            return None, (jsonify({"error": f"ontology {name!r} not found"}), 404)
        return str(mgr.working_path), None

    @app.get("/coverage/ontologies")
    def coverage_ontologies():
        """List ontologies with kernel_profile == 'coverage' (UI enablement)."""
        reg = _get_registry()
        out = []
        for entry in reg.list_ontologies():
            name = entry.get("name")
            man = entry.get("manifest", {})
            if man.get("kernel_profile") == "coverage":
                out.append({"name": name,
                            "description": man.get("description", ""),
                            "fidelity": man.get("fidelity", "curated")})
        return jsonify({"coverage_ontologies": out})

    @app.post("/coverage/score")
    def coverage_score():
        from . import coverage_reason
        body = request.get_json(silent=True) or {}
        name = body.get("ontology") or "NFIP_SFIP_v1"
        wp, err = _coverage_working_path(name)
        if err:
            return err
        try:
            return jsonify(coverage_reason.score(wp))
        except Exception as e:
            return jsonify({"error": f"scoring failed: {e}"}), 500

    @app.post("/coverage/check-claim")
    def coverage_check_claim():
        from . import coverage_reason
        body = request.get_json(silent=True) or {}
        name = body.get("ontology") or "NFIP_SFIP_v1"
        claim = body.get("claim") or {}
        wp, err = _coverage_working_path(name)
        if err:
            return err
        try:
            return jsonify(coverage_reason.check_claim(wp, claim))
        except Exception as e:
            return jsonify({"error": f"claim check failed: {e}"}), 500

    @app.post("/coverage/analyze")
    def coverage_analyze():
        """Analyze NEW policy wording (ephemeral extract + coherence check)."""
        from . import coverage_reason
        body = request.get_json(silent=True) or {}
        wording = body.get("wording") or body.get("clauses")
        if not wording:
            return jsonify({"error": "provide 'wording' text or a 'clauses' list"}), 400
        try:
            return jsonify(coverage_reason.analyze_wording(wording))
        except Exception as e:
            return jsonify({"error": f"analysis failed: {e}"}), 500

    # --- General on-demand coherence reasoning (ANY ontology) -----------------
    # Live reasoner runs, serialised behind the feed via _REASONER_LOCK. Behind
    # auth, so they expose the mechanism (unsatisfiable classes + why), not just
    # a sanitized findings surface.
    @app.post("/ontologies/<name>/coherence-check")
    def ontology_coherence_check(name):
        from . import coherence_reason
        wp, err = _coverage_working_path(name)
        if err:
            return err
        try:
            return jsonify(coherence_reason.coherence_check(wp))
        except Exception as e:
            return jsonify({"error": f"coherence check failed: {e}"}), 500

    @app.post("/ontologies/<name>/fact-check")
    def ontology_fact_check(name):
        from . import coherence_reason
        body = request.get_json(silent=True) or {}
        classes = body.get("classes") or []
        wp, err = _coverage_working_path(name)
        if err:
            return err
        try:
            return jsonify(coherence_reason.fact_pattern_check(wp, classes))
        except Exception as e:
            return jsonify({"error": f"fact check failed: {e}"}), 500

    # --- Coverage Kernel (separate repository, see CK_HOME) --------------------
    # The kernel is its own artifact and is not part of this application. The
    # static half of the page is precomputed; the live assessment takes the same
    # reasoner lock as the feed, without blocking on it.
    from . import ck_service
    ck_service.register(app)

    # --- Aperture (APERTURE-SPEC.md) ------------------------------------------
    # What a review of an artifact can establish, computed before any detector
    # runs. A check that could not have fired is reported as untested, never as
    # clean. The phases live in the aperture package; the routes are the thin
    # part, so they are registered rather than written out here.
    from .aperture import service as aperture_service
    aperture_service.register(app)

    # --- Full report ----------------------------------------------------------
    # Every audit and statistic for one ontology, plus a loadable variant of the
    # OWL. The variant is a separate artifact: no audit result is computed from
    # it, which is why the repair is limited to changes that add no claims.
    from .report import service as report_service
    report_service.register(app)

    # --- Live UML (OWL -> UML) ------------------------------------------------
    # The ontology drawn as a UML class diagram while it is being built: the
    # in-memory graph is snapshotted under the same lock as the feed (tens of
    # ms), rendered by the vendored owl2uml, and a Server-Sent Events stream
    # announces each new revision. /uml is the viewer page.
    from . import live_uml
    live_uml.register(app, _resolve_ontology_for_read, _lock)

    # --- Recognition layer (SPEC-recognition-layer.md P8) ---------------------
    # The chain and the kernel are declared, not inferred: an ontology says
    # which institution it models, and that declaration fixes which of the
    # twelve primitives can fire on it at all.
    @app.get("/recognition/domains")
    def recognition_domains():
        from . import recognition as rec
        return jsonify({
            "domains": [
                {
                    "key": p.key, "name": p.name, "authority": p.authority,
                    "criteria": p.criteria, "assessor": p.assessor,
                    "act": p.act, "effect": p.effect, "remedy": p.remedy,
                    "act_thickness": p.act_thickness, "repair": p.repair,
                    "system_class": p.system_class,
                    "active_strata": list(p.active_strata),
                }
                for p in rec.DOMAIN_PROFILES.values()
            ],
            "chain": [
                {"locus": s.locus.value, "name": s.name, "gloss": s.gloss,
                 "anchors": list(s.anchors), "anchor_gloss": s.anchor_gloss}
                for s in rec.CHAIN
            ],
            "kernel": [
                {"code": p.code, "name": p.name, "stratum": p.stratum,
                 "definition": p.definition, "signature": p.signature,
                 "instruments": [i.value for i in p.instruments]}
                for p in rec.KERNEL.values()
            ],
        })

    @app.get("/ontologies/<name>/recognition-profile")
    def get_recognition_profile(name):
        try:
            return jsonify(_get_registry().recognition_profile(name))
        except Exception:
            return jsonify({"error": f"no such ontology: {name}"}), 404

    @app.put("/ontologies/<name>/recognition-profile")
    def put_recognition_profile(name):
        body = request.get_json(silent=True) or {}
        domain = body.get("domain")
        if not domain:
            return jsonify({"error": "domain is required"}), 400
        try:
            return jsonify(_get_registry().set_recognition_profile(
                name, domain,
                authority=body.get("authority"),
                act_thickness=body.get("act_thickness"),
                repair=body.get("repair"),
            ))
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except Exception:
            return jsonify({"error": f"no such ontology: {name}"}), 404

    @app.post("/ontologies/<name>/kernel-audit")
    def ontology_kernel_audit(name):
        from . import recognition as rec, recognition_audit
        body = request.get_json(silent=True) or {}
        wp, err = _coverage_working_path(name)
        if err:
            return err
        try:
            declared = _get_registry().recognition_profile(name)
            profile = rec.profile_for(declared.get("domain"))
            if (declared.get("act_thickness") != profile.act_thickness
                    or declared.get("repair") != profile.repair):
                from dataclasses import replace
                profile = replace(
                    profile,
                    act_thickness=declared.get("act_thickness"),
                    repair=declared.get("repair"),
                )
            report = recognition_audit.audit(
                wp, profile,
                bfo_path=str(config.BFO_PATH),
                run_reasoner=bool(body.get("run_reasoner", True)),
                sample=int(body.get("sample") or 25),
            )
            report["declared"] = declared.get("declared", False)
            return jsonify(report)
        except Exception as e:
            log.exception("kernel audit failed")
            return jsonify({"error": f"kernel audit failed: {e}"}), 500

    @app.get("/ontologies/<name>/kernel-findings")
    def ontology_kernel_findings(name):
        """Findings the in-loop chain rules ledgered during construction."""
        try:
            mgr = _get_registry().get(name)
        except Exception:
            return jsonify({"error": f"no such ontology: {name}"}), 404
        try:
            entries = ledger_mod.kernel_findings(Path(mgr.working_path))
        except Exception as e:
            return jsonify({"error": f"ledger read failed: {e}"}), 500
        by_type: dict = {}
        by_locus: dict = {}
        for e in entries:
            by_type[e.get("kernel_code")] = by_type.get(e.get("kernel_code"), 0) + 1
            if e.get("locus"):
                by_locus[e["locus"]] = by_locus.get(e["locus"], 0) + 1
        return jsonify({
            "count": len(entries),
            "by_type": by_type,
            "by_locus": by_locus,
            "findings": entries[-200:],
            "note": ("Attribution is 'undetermined' until an analyst decides "
                     "whether a defect belongs to the source or to our "
                     "translation of it."),
        })

    return app