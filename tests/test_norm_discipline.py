"""Norm-encoding discipline (app/norm_discipline.py, PC-27..PC-31, rule 26).

Regression cases from 14 CFR Part 107: partial definitions must not become
equivalences, deontic limits are duties + violation classes, bounds never sit
on legal positions, held-by stays functional, official-act bars are
disabilities, and a system is not a kind of its main component.
"""
from pathlib import Path

import pytest

from app import construction_linter as cl
from app import norm_discipline as nd
from app.schema import Entity, Proposal, QuantityConstraint, Relation

ROOT = Path(__file__).resolve().parent.parent
BFO_PATH = ROOT / "ontology" / "bfo.owl"
OBO = "http://purl.obolibrary.org/obo/"


@pytest.fixture()
def manager(tmp_path):
    pytest.importorskip("owlready2")
    if not BFO_PATH.exists():
        pytest.skip("ontology/bfo.owl missing (scripts/download_bfo.py)")
    from app.ontology_manager import OntologyManager
    return OntologyManager(bfo_path=BFO_PATH, working_path=tmp_path / "working.owl")


@pytest.fixture()
def lof_manager(manager):
    from app import legal_kernel
    if not legal_kernel.merge_lof(manager):
        pytest.skip("LOF kernel not available")
    return manager


def _cls(mgr, local):
    return next((c for c in mgr.working.classes() if c.name == local), None)


def _ent(label, iri, bfo="BFO_0000030", bfo_label="object", **kw):
    return Entity(label=label, iri_suggestion=iri, bfo_type=bfo, bfo_label=bfo_label,
                  kind="class", rationale="t", **kw)


def _hermit(mgr):
    import owlready2 as o
    o.sync_reasoner_hermit(mgr.world, infer_property_values=False, debug=0)


# ------------------------------------------------------- 1. PC-27 partial
def _unmanned_aircraft():
    return Proposal(session_id="t", utterance="Unmanned aircraft means ...", entities=[
        _ent("aircraft", "working:Aircraft", definition="An object that flies.",
             source_span="aircraft"),
        _ent("operation", "working:Operation", bfo="BFO_0000015", bfo_label="process",
             definition="A process of operating.", source_span="operation"),
        _ent("unmanned aircraft", "working:UnmannedAircraft", parent_class="working:Aircraft",
             defined=True,
             definition="An aircraft operated without the possibility of direct human intervention.",
             source_span="Unmanned aircraft means an aircraft operated without the possibility "
                         "of direct human intervention from within or on the aircraft"),
    ], relations=[Relation(s="working:UnmannedAircraft", p="BFO_0000056",
                           o="working:Operation", rationale="t", quantifier="some")])


def _control_station():
    return Proposal(session_id="t", utterance="Control station means ...", entities=[
        _ent("flight control", "working:FlightControl", bfo="BFO_0000015", bfo_label="process",
             definition="A process of controlling a flight.", source_span="flight control"),
        _ent("person", "working:Person", definition="A human being.", source_span="person"),
        _ent("control station", "working:ControlStation", parent_class="BFO_0000040",
             bfo="BFO_0000040", bfo_label="material entity", defined=True,
             definition="An interface used by the remote pilot to control the flight path.",
             source_span="Control station means an interface used by the remote pilot to "
                         "control the flight path of the small unmanned aircraft"),
    ], relations=[Relation(s="working:ControlStation", p="BFO_0000056",
                           o="working:FlightControl", rationale="t", quantifier="some")])


def test_pc27_coverage_flags_unencoded_differentiae():
    missing = nd.definition_coverage(_unmanned_aircraft().entities[2], _unmanned_aircraft())
    assert any("human intervention" in m for m in missing)
    rep = cl.lint(_unmanned_aircraft())
    assert "PC-27" in {f.rule for f in rep.findings}


def test_pc27_full_encoding_is_not_flagged():
    from tests.test_quantity_bounds import _small_ua
    p = _small_ua()
    assert nd.definition_coverage(p.entities[1], p) == []


def test_manned_aircraft_in_operation_is_not_unmanned(manager):
    from owlready2 import Thing
    warns = manager.commit_proposal(_unmanned_aircraft())
    ua, aircraft, op = (_cls(manager, n) for n in ("UnmannedAircraft", "Aircraft", "Operation"))
    assert not ua.equivalent_to, "partial definition must not be an equivalence"
    assert any("partial" in w for w in warns)
    status = manager.world[nd_status_iri()]
    assert status is not None and "partial" in [str(v) for v in status[ua]]
    part_in = manager.world[OBO + "BFO_0000056"]
    with manager.working:
        flight = op("flight_1")
        manned = aircraft("manned_cessna")
        getattr(manned, part_in.python_name).append(flight)
    _hermit(manager)
    assert ua not in manned.INDIRECT_is_a


def test_person_in_flight_control_is_not_a_control_station(manager):
    manager.commit_proposal(_control_station())
    cs, person, fc = (_cls(manager, n) for n in ("ControlStation", "Person", "FlightControl"))
    assert not cs.equivalent_to
    part_in = manager.world[OBO + "BFO_0000056"]
    with manager.working:
        pilot = person("pilot_1")
        getattr(pilot, part_in.python_name).append(fc("control_1"))
    _hermit(manager)
    assert cs not in pilot.INDIRECT_is_a


def nd_status_iri():
    from app import relation_vocab
    return relation_vocab.bfoagent("definitionStatus")


# ------------------------------------------- 2. bound on a legal position
def _reapply(with_process=True):
    ents = [_ent("reapplication restriction", "working:ReapplicationDuty",
                 bfo="BFO_0000020", bfo_label="specifically dependent continuant",
                 parent_class="lof:ODP003_0001002",
                 definition="A duty not to reapply within the waiting period.",
                 source_span="may not reapply for 14 calendar days after the date of the denial",
                 quantity_constraints=[QuantityConstraint(
                     quality="waiting period", comparator="ge", value=14,
                     unit="calendar days",
                     source_span="may not reapply for 14 calendar days after the date of the denial")])]
    rels = []
    if with_process:
        ents.append(_ent("reapplication", "working:Reapplication", bfo="BFO_0000015",
                         bfo_label="process", definition="A process of applying again.",
                         source_span="reapply"))
        rels.append(Relation(s="working:ReapplicationDuty", p="lof:ODP004_0001103",
                             o="working:Reapplication", rationale="t", quantifier="some"))
    return Proposal(session_id="t", utterance="107.71 ... may not reapply for 14 calendar days",
                    entities=ents, relations=rels)


def _has_datatype_bound(cls):
    from owlready2 import ConstrainedDatatype, Restriction, And, Or

    def walk(x):
        if isinstance(x, ConstrainedDatatype):
            return True
        if isinstance(x, Restriction):
            return walk(x.value)
        if isinstance(x, (And, Or)):
            return any(walk(m) for m in x.Classes)
        return False
    return any(walk(e) for e in list(cls.is_a) + list(cls.equivalent_to))


@pytest.mark.parametrize("with_process", [True, False])
def test_107_71_waiting_period_commits_consistently(lof_manager, with_process):
    lof_manager.commit_proposal(_reapply(with_process))   # verify=True raises if incoherent
    duty = _cls(lof_manager, "ReapplicationDuty")
    assert not _has_datatype_bound(duty), "no quantity bound on a legal position"
    viol = [c for c in lof_manager.working.classes() if c.name.endswith("Violation")]
    assert len(viol) == 1
    genus = {getattr(c, "name", "") for c in viol[0].is_a}
    assert ("Reapplication" if with_process else "BFO_0000015") in genus
    _hermit(lof_manager)
    assert duty not in list(lof_manager.world.inconsistent_classes())


# ----------------------------------------------- 3. deontic limits (rule 26)
def _sua_limits(constrains="kind"):
    span_v = "The groundspeed of the small unmanned aircraft may not exceed 87 knots (100 miles per hour)."
    span_a = "The altitude of the small unmanned aircraft cannot be higher than 400 feet above ground level"
    return Proposal(session_id="t", utterance=span_v + " " + span_a, entities=[
        _ent("small unmanned aircraft", "working:SmallUnmannedAircraft",
             definition="An unmanned aircraft under 55 pounds.", source_span=span_v + " " + span_a,
             quantity_constraints=[
                 QuantityConstraint(quality="groundspeed", comparator="le", value=87, unit="knots",
                                    constrains=constrains, source_span=span_v),
                 QuantityConstraint(quality="altitude", comparator="le", value=400, unit="feet",
                                    constrains=constrains, source_span=span_a)]),
    ])


def test_pc28_flags_deontic_limit_encoded_as_kind():
    rules = [v.rule for v in cl.lint(_sua_limits("kind")).violations]
    assert rules.count("PC-28") == 2
    rep = cl.lint(_sua_limits("conduct"))
    assert not {"PC-28", "PC-19"} & {v.rule for v in rep.violations}, "87 knots and 400 feet encoded"


def test_deontic_limits_yield_duty_and_violation_not_bearer_bound(lof_manager):
    import owlready2 as o
    lof_manager.commit_proposal(_sua_limits("kind"))
    sua = _cls(lof_manager, "SmallUnmannedAircraft")
    assert not _has_datatype_bound(sua), "no subClassOf bound on the bearer class"
    names = {c.name for c in lof_manager.working.classes()}
    assert {"SmallUnmannedAircraft_GroundspeedViolation",
            "SmallUnmannedAircraft_AltitudeViolation"} <= names
    duties = [_cls(lof_manager, n) for n in ("SmallUnmannedAircraft_GroundspeedDuty",
                                             "SmallUnmannedAircraft_AltitudeDuty")]
    assert all(duties)
    lof_duty = lof_manager.world[nd.LOF_NS + nd.DUTY]
    assert all(lof_duty in d.ancestors() for d in duties)
    # a fast drone is a breach; the class itself does not forbid it
    viol = _cls(lof_manager, "SmallUnmannedAircraft_GroundspeedViolation")
    speed = next(c for c in lof_manager.working.classes() if "groundspeed" in [str(x) for x in c.label])
    knots = next(p for p in lof_manager.working.data_properties() if p.name == "hasValueInKnots")
    bearer_of = lof_manager.world[OBO + "BFO_0000196"]
    with lof_manager.working:
        d = sua("fast_drone")
        s = speed("s1")
        setattr(s, knots.python_name, 120.0)
        getattr(d, bearer_of.python_name).append(s)
    o.sync_reasoner_hermit(lof_manager.world, infer_property_values=False, debug=0)
    assert viol in d.INDIRECT_is_a


# ------------------------------------------------- 4. intersectionOf dedupe
def test_dedupe_intersections_on_save(manager):
    import owlready2 as o
    with manager.working:
        a = o.types.new_class("DupA", (o.Thing,))
        b = o.types.new_class("DupB", (o.Thing,))
        p = o.types.new_class("dupP", (o.ObjectProperty,))
        b.equivalent_to.append(o.And([a, p.some(a), a, p.some(a)]))
    assert nd.dedupe_and([a, a, p.some(a), p.some(a)]) == [a, p.some(a)] or \
        len(nd.dedupe_and([a, a, p.some(a), p.some(a)])) == 2
    manager.save()
    text = manager.working_path.read_text()
    assert len(b.equivalent_to[0].Classes) == 2
    assert text.count("#DupA") >= 1


# ----------------------------------------------- 5. distributive subjects
def _distributive():
    rels = [Relation(s="working:ObserveDuty", p="lof:ODP003_0001100", o=o, rationale="t",
                     quantifier="some")
            for o in ("working:RemotePilotInCommand", "working:PersonManipulatingControls",
                      "working:VisualObserver")]
    ents = [_ent("observe duty", "working:ObserveDuty", bfo="BFO_0000020",
                 bfo_label="specifically dependent continuant", parent_class="lof:ODP003_0001002",
                 definition="A duty to maintain visual line of sight.",
                 source_span="the remote pilot in command, the person manipulating the flight "
                             "controls, or the visual observer must be able to see the aircraft")]
    ents += [_ent(n, f"working:{i}", definition=f"A {n}.", source_span=n)
             for n, i in (("remote pilot in command", "RemotePilotInCommand"),
                          ("person manipulating controls", "PersonManipulatingControls"),
                          ("visual observer", "VisualObserver"))]
    return Proposal(session_id="t", utterance="A, B, or C must ...", entities=ents, relations=rels)


def test_distributive_subject_one_position_per_party(lof_manager):
    from owlready2 import Restriction
    assert "PC-29" in {f.rule for f in cl.lint(_distributive()).findings}
    lof_manager.commit_proposal(_distributive())
    held_by = lof_manager.world[nd.LOF_NS + nd.HELD_BY]
    per_class = {}
    for c in lof_manager.working.classes():
        n = sum(1 for r in c.is_a if isinstance(r, Restriction) and r.property is held_by)
        if n and c.name.startswith("ObserveDuty"):
            per_class[c.name] = n
    assert per_class and max(per_class.values()) == 1
    assert len(per_class) == 3 and "ObserveDuty" not in per_class
    base = _cls(lof_manager, "ObserveDuty")
    assert all(base in _cls(lof_manager, n).is_a for n in per_class)


# --------------------------------------------------- 6. official-act bars
def _waiver_bar():
    return Proposal(session_id="t", utterance="No waiver will be issued for operations over people.",
                    entities=[
                        _ent("waiver", "working:Waiver", bfo="BFO_0000031",
                             bfo_label="generically dependent continuant",
                             definition="A certificate of waiver.",
                             source_span="No waiver will be issued for operations over people"),
                        _ent("authorized operation", "working:AuthorizedOperation",
                             bfo="BFO_0000031", bfo_label="generically dependent continuant",
                             definition="An authorization.", source_span="authorized operation"),
                    ],
                    relations=[Relation(s="working:Waiver", p="rdfs:subClassOf",
                                        o="not working:AuthorizedOperation", rationale="t")])


def test_official_act_bar_is_disability_not_complement(lof_manager):
    from owlready2 import Not
    assert "PC-30" in {v.rule for v in cl.lint(_waiver_bar()).violations}
    lof_manager.commit_proposal(_waiver_bar())
    waiver = _cls(lof_manager, "Waiver")
    assert not any(isinstance(x, Not) for x in waiver.is_a)
    dis = _cls(lof_manager, "WaiverDisability")
    assert dis is not None
    assert lof_manager.world[nd.LOF_NS + nd.DISABILITY] in dis.ancestors()


# ------------------------------------------- 7. a system is not its part
def _small_uas():
    return Proposal(session_id="t", utterance="Small UAS means ...", entities=[
        _ent("small unmanned aircraft", "working:SmallUnmannedAircraft",
             definition="An unmanned aircraft under 55 pounds.", source_span="small unmanned aircraft"),
        _ent("small unmanned aircraft system", "working:SmallUAS",
             parent_class="working:SmallUnmannedAircraft",
             definition="A small unmanned aircraft and its associated elements.",
             source_span="Small unmanned aircraft system (small UAS) means a small unmanned "
                         "aircraft and its associated elements (including communication links)"),
    ])


def test_system_is_not_subclass_of_main_component(manager):
    from owlready2 import Restriction
    assert "PC-31" in {v.rule for v in cl.lint(_small_uas()).violations}
    manager.commit_proposal(_small_uas())
    uas, sua = _cls(manager, "SmallUAS"), _cls(manager, "SmallUnmannedAircraft")
    assert sua not in uas.ancestors()
    has_part = manager.world[OBO + "BFO_0000178"]
    assert any(isinstance(r, Restriction) and r.property is has_part and r.value is sua
               for r in uas.is_a)


def test_system_lint_ignores_ordinary_parent():
    p = _small_uas()
    p.entities[1].source_span = "Small UAS means a small unmanned aircraft weighing less than 55 pounds"
    assert "PC-31" not in {v.rule for v in cl.lint(p).violations}


# ------------------------------------------------------- 8. claim cards
def test_claim_card_shows_source_locator():
    html = (ROOT / "client" / "index.html").read_text()
    assert "function claimLocator(c)" in html
    assert "${esc(c.section)}" not in html
    assert "esc(claimLocator(c))" in html
