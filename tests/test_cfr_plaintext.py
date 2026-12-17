"""Plain-text CFR extraction (14 CFR 107 excerpt, tests/fixtures/cfr107_excerpt.txt).

The excerpt is cut from 14 CFR Part 107 (107.3 visual observer, 107.7,
107.9, 107.29, 107.51, 107.65, 107.205). The LLM is replaced by a fake that
returns the claims a model typically returns -- including the defects this
fix targets (one obligation per alternative, limbs as standalone duties,
enumerated definitions split, a lead-in-only quote) -- so every assertion
here is about the deterministic pipeline around the model.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import construction_linter as cl
from app import grounding, legal_source as ls, provision_structure as ps, role_discipline as rd
from app.extractor import ClaimExtractor
from app.schema import Entity, Proposal, Relation

REPO = Path(__file__).resolve().parents[1]
TEXT = (REPO / "tests" / "fixtures" / "cfr107_excerpt.txt").read_text(encoding="utf-8")
BFO_PATH = REPO / "ontology" / "bfo.owl"


def _c(quote, clause="norm", modality="obligation", subject="", claim="c", q="every"):
    return {"claim": claim, "source_quote": quote, "clause_type": clause, "modality": modality,
            "subject": subject, "quantifier": q, "confidence": "high"}


# What a model returns for the excerpt, defects included.
MODEL_CLAIMS = [
    _c("Visual observer means a person who is designated by the remote pilot in command",
       "definition", "none", "visual observer", q="definitional"),
    _c("must, upon request, allow the Administrator to make any test or inspection",
       subject="visual observer"),
    # 107.9: (b)'s exception limbs, each as a claim
    _c("The cost of repair (including materials and labor) does not exceed $500",
       "condition", "none", "cost of repair"),
    _c("The fair market value of the property does not exceed $500 in the event of total loss",
       "condition", "none", "fair market value"),
    # 107.29(c): civil twilight split into three definitions
    _c("Except for Alaska, a period of time that begins 30 minutes before official sunrise",
       "definition", "none", "civil twilight", q="definitional"),
    _c("Except for Alaska, a period of time that begins at official sunset", "definition", "none",
       "civil twilight", q="definitional"),
    _c("In Alaska, the period of civil twilight as defined in the Air Almanac", "definition", "none",
       "civil twilight", q="definitional"),
    # 107.51
    _c("The groundspeed of the small unmanned aircraft may not exceed 87 knots", modality="prohibition",
       subject="groundspeed"),
    _c("The altitude of the small unmanned aircraft cannot be higher than 400 feet above ground level, "
       "unless the small unmanned aircraft:", modality="prohibition", subject="altitude"),
    _c("Is flown within a 400-foot radius of a structure", subject="small unmanned aircraft"),
    _c("Does not fly higher than 400 feet above the structure's immediate uppermost limit",
       modality="prohibition", subject="small unmanned aircraft"),
    # 107.65: one obligation per alternative
    _c("Passed an initial aeronautical knowledge test", subject="initial aeronautical knowledge test"),
    _c("Passed a recurrent aeronautical knowledge test", subject="recurrent aeronautical knowledge test"),
    _c("passed either an initial or recurrent training course", subject="training course"),
    # 4c: a lead-in-only quote for a claim about a different thing
    _c("A certificate of waiver issued pursuant to § 107.200 may authorize a deviation from the "
       "following regulations of this subpart:", "norm", "permission", "civil penalty"),
]


class _FakeClient:
    def __init__(self, claims):
        self.claims = claims
        self.messages = SimpleNamespace(create=self.create)

    def create(self, **kw):
        prompt = kw["messages"][0]["content"]
        body = prompt.split('"""', 1)[-1]
        found = [c for c in self.claims if c["source_quote"] in body]
        return SimpleNamespace(
            content=[SimpleNamespace(text=json.dumps({"claims": found}))], stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=0,
                                  cache_creation_input_tokens=0))


def _extract(text=TEXT, claims=MODEL_CLAIMS):
    x = ClaimExtractor.__new__(ClaimExtractor)
    x.client, x.model, x._on_usage = _FakeClient(claims), "fake", None
    act, title = ls.detect_act(text)
    return x.extract_legal_chunk(text, genre="legislation", act_id=act or "14 CFR 107",
                                 act_title=title)


@pytest.fixture(scope="module")
def claims():
    return _extract()


def _with(claims, words):
    return [c for c in claims if words in c["source_quote"]]


# ------------------------------------------------------------ 5a / 5b
def test_plain_text_cfr_is_legislation():
    assert ls.detect_format(TEXT) == "cfr-text"
    assert grounding.detect_genre(TEXT) == "legislation"
    assert grounding.resolve_genre("auto", TEXT) == "legislation"
    assert ls.to_text(TEXT) == (TEXT, "cfr-text")
    # prose with "must" is still not legislation
    assert grounding.detect_genre("We must ask what a substance is. " * 50) == "philosophy"


def test_no_unknown_locators_and_nested_points(claims):
    assert claims and all(c["locator"] != "unknown" for c in claims)
    units = ls.split_units(TEXT)
    locs = {u.locator for u in units}
    assert {"sec_107.9/pnt_b/pnt_1", "sec_107.51/pnt_b/pnt_2", "sec_107.29/pnt_c/pnt_3"} <= locs
    vo = _with(claims, "Visual observer means")[0]
    assert vo["locator"] == "sec_107.3"


def test_repeated_quote_resolved_by_reading_cursor():
    passage = "§ 1.1 A.\n(a) X must report.\n§ 1.2 B.\n(a) X must report.\n"
    first = ps.place("X must report.", passage, 0)
    second = ps.place("X must report.", passage, first[0] + 1)
    assert second[0] > first[0]
    units = ls.split_units(passage)
    assert ps.unit_at(second[0], units).locator == "sec_1.2/pnt_a"


# ------------------------------------------------------------ 2 / 3 / 4
def test_107_65_alternatives_are_one_disjunctive_claim(claims):
    rec = [c for c in claims if "aeronautical knowledge test" in c["source_quote"]
           or "training course" in c["source_quote"]]
    assert len(rec) == 1
    st = rec[0]["structure"]
    assert st["connective"] == "or" and st["kind"] == "alternatives" and len(st["limbs"]) == 3
    assert rec[0]["source_quote"] in TEXT   # verbatim slice


def test_civil_twilight_is_one_definition(claims):
    ct = [c for c in claims if "Alaska" in c["source_quote"]]
    assert len(ct) == 1
    assert ct[0]["clause_type"] == "definition" and ct[0]["structure"]["kind"] == "definition"
    assert len(ct[0]["structure"]["limbs"]) == 3


def test_107_51b_exception_attached_to_parent(claims):
    alt = [c for c in claims if "400 feet" in c["source_quote"]]
    assert len(alt) == 1, "limbs folded into the altitude limit"
    c = alt[0]
    assert c["source_quote"].startswith("(b) The altitude") or "The altitude" in c["source_quote"]
    assert c["structure"]["kind"] == "exception" and c["structure"]["connective"] == "and"
    assert not any(ps.is_fragment(x["source_quote"]) and not x.get("structure")
                   for x in claims if x.get("clause_type") != "definition")
    # the 107.51 limitations themselves stay separate norms (an "and" list)
    assert _with(claims, "87 knots")


def test_107_9b_exception_limbs_union(claims):
    pr = [c for c in claims if "$500" in c["source_quote"]]
    assert len(pr) == 1 and pr[0]["structure"]["connective"] == "or"


def test_lead_in_only_quote_goes_to_review(claims):
    w = _with(claims, "may authorize a deviation")
    assert w and "civil penalty" in w[0]["review_reason"]


def test_defined_in_is_a_designation():
    d = ps.designation("The term small UAS is defined in § 107.3 of this chapter.")
    assert d == {"term": "small UAS", "cites": "§ 107.3 of this chapter"}
    cl_ = ps.apply_hygiene([_c("The term small UAS is defined in § 107.3 of this chapter.",
                               "definition", "none", "small UAS")])[0]
    assert cl_["clause_type"] == "other" and cl_["designation"]["term"] == "small UAS"


# ------------------------------------------------------------ 6
def test_coverage_pass_finds_missed_provisions(claims):
    kept = [c for c in claims if "$500" not in c["source_quote"]]
    locs = [c["locator"] for c in kept]
    quotes = [c["source_quote"] for c in kept]
    gaps = [g["locator"] for g in ps.coverage_gaps(TEXT, locs, quotes=quotes)]
    assert "sec_107.9" in gaps            # 107.9 ($500 property damage) missed
    # 107.205: only its lead-in was quoted; the waivable list is missed
    assert {"sec_107.205/pnt_a", "sec_107.205/pnt_b", "sec_107.205/pnt_c"} <= set(gaps)
    # merged claims cover their limbs; extracted provisions are not gaps
    assert not {"sec_107.65/pnt_a", "sec_107.29/pnt_c", "sec_107.51/pnt_b", "sec_107.51/pnt_a"} & set(gaps)
    batches = ps.gap_batches(TEXT, ps.coverage_gaps(TEXT, locs, quotes=quotes), 4000)
    assert all(b["text"] in TEXT for b in batches)
    assert any("$500" in b["text"] for b in batches)


# ------------------------------------------------------------ 1
def _vo_bearer():
    return Proposal(session_id="t", utterance="Visual observer means a person who is designated ...",
                    entities=[
        Entity(label="visual observer", iri_suggestion="working:VisualObserver",
               bfo_type="BFO_0000030", bfo_label="object", kind="class", rationale="t",
               parent_class="working:HumanBeing", definition="A person designated to assist.",
               source_span="Visual observer means a person who is designated by the remote pilot in "
                           "command to assist the remote pilot in command"),
        Entity(label="human being", iri_suggestion="working:HumanBeing", bfo_type="BFO_0000030",
               bfo_label="object", kind="class", rationale="t", definition="An organism of the "
               "species Homo sapiens."),
        Entity(label="inspection duty", iri_suggestion="working:InspectionDuty",
               bfo_type="BFO_0000020", bfo_label="sdc", kind="class", rationale="t",
               parent_class="lof:ODP003_0001002", definition="A duty to allow inspection.",
               source_span="must, upon request, allow the Administrator to make any test or inspection"),
    ], relations=[Relation(s="working:InspectionDuty", p="lof:ODP003_0001100",
                           o="working:VisualObserver", rationale="held by", quantifier="some")])


def test_pc24_flags_agent_noun_as_bearer_and_rewrite_makes_role():
    rep = cl.lint(_vo_bearer())
    assert "PC-24" in {v.rule for v in rep.violations}
    assert rd.conflation(_vo_bearer()) == ["visual observer"]
    new, notes = rd.role_rewrite(_vo_bearer())
    vo = next(e for e in new.entities if e.label == "visual observer")
    assert vo.bfo_type == "BFO_0000023" and vo.parent_class is None
    assert any(r.p == "BFO_0000197" and r.s == "working:VisualObserver" for r in new.relations)
    held = next(r for r in new.relations if r.p.endswith("ODP003_0001100"))
    assert held.o == "working:VisualObserverHolder"
    assert "PC-24" not in {v.rule for v in cl.lint(new).violations}
    assert notes and "role/bearer conflation" in notes[0]


def test_role_discipline_flag_off(monkeypatch):
    from app import config
    monkeypatch.setattr(config, "QS_REQUIRE_ROLE_DISCIPLINE", False)
    assert "PC-24" not in {v.rule for v in cl.lint(_vo_bearer()).violations}


def test_pc25_and_pc26():
    def ent(label, span):
        return Entity(label=label, iri_suggestion=f"working:{label.title().replace(' ', '')}",
                      bfo_type="BFO_0000020", bfo_label="sdc", kind="class", rationale="t",
                      parent_class="lof:ODP003_0001002", definition="A duty.", source_span=span)
    p = Proposal(session_id="t", utterance="unless that person has completed one of the following:",
                 entities=[ent("initial test duty", "(a) Passed an initial aeronautical knowledge test"),
                           ent("recurrent test duty", "(b) Passed a recurrent aeronautical knowledge test")])
    assert "PC-25" in {v.rule for v in cl.lint(p).violations}
    q = Proposal(session_id="t", utterance="Is flown within a 400-foot radius of a structure",
                 entities=[ent("radius duty", "Is flown within a 400-foot radius of a structure")])
    assert "PC-26" in {v.rule for v in cl.lint(q).violations}
    q2 = q.model_copy(update={"utterance": "GOVERNING PROVISION: \"... unless the aircraft:\"\n"
                                            + q.utterance})
    assert "PC-26" not in {v.rule for v in cl.lint(q2).violations}


@pytest.fixture()
def manager(tmp_path):
    pytest.importorskip("owlready2")
    if not BFO_PATH.exists():
        pytest.skip("ontology/bfo.owl missing")
    from app import legal_kernel
    from app.ontology_manager import OntologyManager
    m = OntologyManager(bfo_path=BFO_PATH, working_path=tmp_path / "working.owl")
    legal_kernel.merge_lof(m)
    return m


def test_vo_role_and_107_7_duties_consistent_under_hermit(manager):
    """107.7(b): duties of the remote pilot in command, visual observer,
    owner and operator. As roles with P-2 holders they are coherent; as
    'held by' the role they would not be (held by ranges over material
    entities), which is the conflation the rewrite removes."""
    ents = [Entity(label="human being", iri_suggestion="working:HumanBeing", bfo_type="BFO_0000030",
                   bfo_label="object", kind="class", rationale="t",
                   definition="An organism of the species Homo sapiens.")]
    rels = []
    for role in ("visual observer", "owner", "operator", "remote pilot in command"):
        bad = _vo_bearer()
        local = "".join(w.title() for w in role.split())
        e = bad.entities[0].model_copy(update={"label": role, "iri_suggestion": f"working:{local}"})
        duty = bad.entities[2].model_copy(update={"label": f"{role} inspection duty",
                                                  "iri_suggestion": f"working:{local}InspectionDuty"})
        p = Proposal(session_id="t", utterance="u", entities=[e, bad.entities[1], duty],
                     relations=[Relation(s=duty.iri_suggestion, p="lof:ODP003_0001100",
                                         o=e.iri_suggestion, rationale="held by", quantifier="some")])
        fixed, _ = rd.role_rewrite(p)
        ents += [x for x in fixed.entities if x.label != "human being"]
        rels += fixed.relations
    proposal = Proposal(session_id="t", utterance="107.7", entities=ents, relations=rels)
    assert not {v.rule for v in cl.lint(proposal, manager=manager).violations} & {"PC-24"}
    ok, unsat, detail = manager.check_coherence_dry_run(proposal)
    assert ok, (unsat, detail)
    manager.commit_proposal(proposal)
    vo = next(c for c in manager.working.classes() if c.name == "VisualObserver")
    assert any(getattr(a, "name", "") == "BFO_0000023" for a in vo.ancestors())


def _vo_bearer_clean():
    """The conflation alone: visual observer as a kind of human being."""
    return Proposal(session_id="t", utterance="Visual observer means a person who is designated ...",
                    entities=[
        Entity(label="human being", iri_suggestion="working:HumanBeing", bfo_type="BFO_0000030",
               bfo_label="object", kind="class", rationale="t",
               definition="An organism of the species Homo sapiens."),
        Entity(label="visual observer", iri_suggestion="working:VisualObserver",
               bfo_type="BFO_0000030", bfo_label="object", kind="class", rationale="t",
               parent_class="working:HumanBeing", defined=False,
               definition="A human being designated by the remote pilot in command to assist."),
    ])


def test_gate_names_role_bearer_conflation_and_repairs(manager):
    from app import coherence_gate as g
    run = g.run_with_policy(_vo_bearer_clean(), manager, policy=g.GatePolicy.REJECT_RESAMPLE,
                            resample_fn=None, max_attempts=0, run_reasoner=True)
    assert run.outcome == g.GateOutcome.ACCEPT, run.events
    assert any(e.get("policy_action") == "role_rewrite" for e in run.events)
    assert any("role/bearer conflation" in (e.get("reason") or "") for e in run.events)
    vo = next(e for e in run.proposal.entities if e.label == "visual observer")
    assert vo.bfo_type == "BFO_0000023"
