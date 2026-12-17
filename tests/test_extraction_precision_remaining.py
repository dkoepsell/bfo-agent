"""SPEC-extraction-precision.md section 4 (4.1-4.6)."""
from __future__ import annotations

from pathlib import Path

import pytest

from app import construction_linter as cl
from app import cross_refs, evidence, quantities as Q, text_structure as ts
from app.schema import Entity, Proposal, QuantityConstraint

REPO = Path(__file__).resolve().parents[1]
BFO_PATH = REPO / "ontology" / "bfo.owl"


# ---------------------------------------------------------------- 4.1
def test_stated_block_lists_parsed_quantities_and_is_empty_without_any():
    block = Q.stated_block("weighing less than 55 pounds on takeoff",
                           "may not exceed a groundspeed of 87 knots",
                           "weighing less than 55 pounds")
    assert "STATED QUANTITIES" in block
    assert sum("value 55" in ln for ln in block.splitlines()) == 1, "duplicates merged"
    assert "'pound'" in block and "comparator lt" in block
    assert "87" in block
    assert Q.stated_block("By substance I mean that which is in itself.") == ""


def test_proposer_rules_carry_stated_quantities():
    from app import orchestrator
    claim = {"claim": "A small UA weighs less than 55 pounds.",
             "source_quote": "weighing less than 55 pounds on takeoff"}
    assert "STATED QUANTITIES" in orchestrator._stated_quantities(claim)
    assert orchestrator._stated_quantities({"claim": "God exists."}) == ""
    assert orchestrator._stated_quantities(None) == ""


# ---------------------------------------------------------------- 4.2
def _ent(label, iri, span, defined=False, definition="A thing that is defined here."):
    return Entity(label=label, iri_suggestion=iri, bfo_type="BFO_0000030", bfo_label="object",
                  kind="class", rationale="t", definition=definition, source_span=span,
                  defined=defined)


def test_pc21_flags_definition_credited_to_passage_that_defines_another_term():
    span = ("Small unmanned aircraft means an unmanned aircraft weighing less than "
            "55 pounds on takeoff, including everything that is on board.")
    bad = Proposal(session_id="t", utterance="u", entities=[
        _ent("serious injury", "working:SeriousInjury", span)])
    v = [x for x in cl.lint(bad).violations if x.rule == "PC-21"]
    assert v and "small unmanned aircraft" in v[0].suggested_rewrite
    ok = Proposal(session_id="t", utterance="u", entities=[
        _ent("small unmanned aircraft", "working:SmallUnmannedAircraft", span)])
    assert not [x for x in cl.lint(ok).violations if x.rule == "PC-21"]


def test_pc21_accepts_plural_and_introduced_synonym():
    span = 'Unmanned aircraft systems (hereinafter "UAS") means the aircraft and its controls.'
    e = _ent("UAS", "working:UAS", span)
    assert not cl._check_attribution(Proposal(session_id="t", utterance="u", entities=[e]))
    e2 = _ent("unmanned aircraft system", "working:UnmannedAircraftSystem", span)
    assert not cl._check_attribution(Proposal(session_id="t", utterance="u", entities=[e2]))


def test_pc21_is_a_finding_in_faithful_mode():
    span = "Small unmanned aircraft means an unmanned aircraft weighing less than 55 pounds."
    p = Proposal(session_id="t", utterance="u", entities=[
        _ent("serious injury", "working:SeriousInjury", span)])
    rep = cl.lint(p, fidelity="faithful")
    assert not [x for x in rep.violations if x.rule == "PC-21"]
    assert [f for f in rep.findings if f.rule == "PC-21"]


def test_pc21_ignores_non_definitional_helper_spans():
    span = "The remote pilot must yield right of way to all aircraft."
    p = Proposal(session_id="t", utterance="u", entities=[
        _ent("right of way", "working:RightOfWay", span)])
    assert not cl._check_attribution(p)


# ---------------------------------------------------------------- 4.3
def test_evidence_tiers_inferred_and_clamped():
    assert evidence.tier_for_claim({"act_id": "14 CFR 107", "genre": "legislation"}) == "binding"
    assert evidence.tier_for_claim({"act_title": "Advisory Circular 107-2A"}) == "guidance"
    assert evidence.tier_for_claim({"evidence_tier": "secondary"}) == "secondary"
    assert evidence.clamp("binding", "guidance") == "guidance"
    assert evidence.clamp("other", "binding") == "other"
    assert evidence.clamp(None, "binding") == "binding"
    assert evidence.higher("binding", "guidance")


def test_stamp_provenance_never_credits_above_source_tier():
    from app import legal_drafting
    e = _ent("serious injury", "working:SeriousInjury", "serious injury means")
    e.evidence_tier = "binding"
    p = Proposal(session_id="t", utterance="u", entities=[e])
    claim = {"genre": "legislation", "act_title": "FAA guidance on serious injury",
             "act_id": "FAA-AC-107", "quote_verified": True,
             "source_quote": "serious injury means an injury that requires hospitalization",
             "claim": "c", "locator": "sec_2"}
    legal_drafting.stamp_provenance(p, claim)
    assert p.entities[0].evidence_tier == "guidance"


def test_undefined_and_tier_annotations_written():
    from rdflib import Graph, URIRef
    from app import content_quality, relation_vocab as rv
    g = Graph()
    e = Entity(label="serious injury", iri_suggestion="working:SeriousInjury", bfo_type="BFO_0000016",
               bfo_label="disposition", kind="class", rationale="t",
               definition_status="absent-in-source", source_act="14 CFR 107")
    content_quality.annotate_new_class(g, "http://x#SeriousInjury", e)
    assert (URIRef("http://x#SeriousInjury"), URIRef(rv.bfoagent("undefinedInSource")), None) in g
    g2 = Graph()
    e2 = _ent("small UA", "working:SmallUA", "small UA means", definition="A UA under 55 lb.")
    e2.evidence_tier = "binding"
    content_quality.annotate_new_class(g2, "http://x#SmallUA", e2)
    assert (URIRef("http://x#SmallUA"), URIRef(rv.bfoagent("evidenceTier")), None) in g2


# ---------------------------------------------------------------- 4.4
def test_extract_citations_across_genres():
    c = cross_refs.extract("as required by § 107.5(a) and Article 6(1); see Section 3 "
                           "(Smith 2019, p. 4) and IP8")
    targets = {(x["kind"], x["target"], x["sub"]) for x in c}
    assert ("section", "sec_107.5", "(a)") in targets
    assert ("article", "art_6", "(1)") in targets
    assert ("section", "sec_3", "") in targets
    assert ("author-year", "smith_2019", "4") in targets
    assert ("proposition", "prop_IP8", "") in targets


def test_audit_reports_citation_of_repealed_or_absent_unit():
    units = [
        {"locator": "sec_107.5", "text": "§ 107.5 [Reserved]"},
        {"locator": "sec_107.160", "text": "§ 107.160 ... (d)(2)(ii) the requirements of § 107.5(a); "
                                           "and § 107.31 applies"},
        {"locator": "sec_107.31", "text": "§ 107.31 Visual line of sight aircraft operation."},
    ]
    rep = cross_refs.audit(units)
    by_target = {d["target"]: d["status"] for d in rep["dangling"]}
    assert by_target == {"sec_107.5": "reserved"}
    rep2 = cross_refs.audit(units[1:])
    assert {d["target"]: d["status"] for d in rep2["dangling"]} == {"sec_107.5": "absent"}


def test_inventory_sidecar_roundtrip(tmp_path):
    wp = tmp_path / "working.owl"
    cross_refs.save_inventory(wp, "14 CFR 107", {"sec_107.5": "reserved"})
    assert cross_refs.load_inventory(wp, "14 CFR 107") == {"sec_107.5": "reserved"}
    assert cross_refs.load_inventory(wp, "other") is None


# ---------------------------------------------------------------- 4.5
SPINOZA = """PART I
CONCERNING GOD
DEFINITIONS
I. By that which is self-caused I mean that of which the essence involves existence.
III. By substance I mean that which is in itself, and is conceived through itself.
AXIOMS
I. Everything which exists, exists either in itself or in something else.
PROPOSITION VIII
Every substance is necessarily infinite.
"""

PAPER = """Chapter 3
3.2 Methods
Patients received 5 mg/kg daily for at most 10 days.
3.3 Results
Mortality fell.
"""


def test_section_locators_philosophy_and_science():
    assert ts.locate("By substance I mean", SPINOZA) == "prop_ID3"
    assert ts.locate("Everything which exists", SPINOZA) == "prop_IA1"
    assert ts.locate("Every substance is necessarily infinite", SPINOZA) == "prop_IP8"
    assert ts.locate("Patients received 5 mg/kg", PAPER) == "chap_3/sec_3.2"
    assert ts.locate("Mortality fell", PAPER) == "chap_3/sec_3.3"
    assert ts.split_sections("just a paragraph of prose with no headings.") == []


def test_locate_claims_sets_locator_on_non_legal_claims():
    from app import orchestrator
    claims = [{"source_quote": "Mortality fell."}, {"source_quote": "not in text"}]
    orchestrator._locate_claims(claims, PAPER, "chap_3")
    assert claims[0]["locator"] == "chap_3/sec_3.3"
    assert claims[1]["locator"] == "chap_3"


# ---------------------------------------------------------------- 4.6
@pytest.fixture()
def manager(tmp_path):
    pytest.importorskip("owlready2")
    if not BFO_PATH.exists():
        pytest.skip("ontology/bfo.owl missing (scripts/download_bfo.py)")
    from app.ontology_manager import OntologyManager
    return OntologyManager(bfo_path=BFO_PATH, working_path=tmp_path / "working.owl")


def _operation(constrains="conduct"):
    return Proposal(session_id="t", utterance="may not exceed 87 knots", entities=[
        Entity(label="unmanned aircraft", iri_suggestion="working:UnmannedAircraft",
               bfo_type="BFO_0000030", bfo_label="object", kind="class", rationale="t",
               definition="An aircraft with no human on board.",
               source_span="unmanned aircraft means an aircraft operated without a human on board"),
        Entity(label="small UAS operation", iri_suggestion="working:SmallUASOperation",
               bfo_type="BFO_0000015", bfo_label="process", kind="class", rationale="t",
               definition="A process of operating a small UAS.",
               source_span="The groundspeed of the small unmanned aircraft may not exceed 87 knots",
               quantity_constraints=[QuantityConstraint(
                   quality="groundspeed", comparator="le", value=87, unit="knots",
                   path="participant", participant="working:UnmannedAircraft",
                   constrains=constrains)]),
    ])


def test_conduct_bound_mints_violation_class_that_classifies_a_breach(manager):
    import owlready2 as o
    manager.commit_proposal(_operation())
    viol = [c for c in manager.working.classes() if c.name.endswith("Violation")]
    assert len(viol) == 1 and viol[0].equivalent_to
    v = viol[0]
    ua = next(c for c in manager.working.classes() if c.name == "UnmannedAircraft")
    speed = next(c for c in manager.working.classes() if "groundspeed" in [str(l) for l in c.label])
    prop = next(p for p in manager.working.data_properties() if p.name == "hasValueInKnots")
    proc = manager.world["http://purl.obolibrary.org/obo/BFO_0000015"]
    has_part = manager.world["http://purl.obolibrary.org/obo/BFO_0000057"]
    bearer_of = manager.world["http://purl.obolibrary.org/obo/BFO_0000196"] or \
        manager.world["http://purl.obolibrary.org/obo/RO_0000053"]
    with manager.working:
        fast, slow = proc("fast_flight"), proc("slow_flight")
        d1, d2 = ua("drone_fast"), ua("drone_slow")
        s1, s2 = speed("s_fast"), speed("s_slow")
        setattr(s1, prop.python_name, 100.0)
        setattr(s2, prop.python_name, 50.0)
        getattr(d1, bearer_of.python_name).append(s1)
        getattr(d2, bearer_of.python_name).append(s2)
        getattr(fast, has_part.python_name).append(d1)
        getattr(slow, has_part.python_name).append(d2)
        o.sync_reasoner_hermit(manager.world, infer_property_values=False, debug=0)
    assert v in fast.INDIRECT_is_a
    assert v not in slow.INDIRECT_is_a


def test_kind_bound_mints_no_violation_class(manager):
    p = Proposal(session_id="t", utterance="u", entities=[
        Entity(label="small drone", iri_suggestion="working:SmallDrone",
               bfo_type="BFO_0000030", bfo_label="object", kind="class", rationale="t",
               definition="A drone weighing less than 55 pounds.",
               source_span="a drone weighing less than 55 pounds",
               quantity_constraints=[QuantityConstraint(quality="takeoff weight", comparator="lt",
                                                        value=55, unit="pounds")])])
    manager.commit_proposal(p)
    assert not [c for c in manager.working.classes() if c.name.endswith("Violation")]


def test_dry_run_with_violation_class_leaves_no_trace(manager):
    before = {c.name for c in manager.working.classes()}
    ok, _ = manager.check_consistency_dry_run(_operation())
    assert ok
    assert {c.name for c in manager.working.classes()} == before
