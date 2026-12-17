"""Measured bounds and defined classes (app/quantities.py, PC-19, PC-20).

Domain-general: aviation, pharmacology, engineering and age limits are
parsed the same way, written as datatype restrictions, and used by the
reasoner to classify individuals."""
from pathlib import Path

import pytest

from app import construction_linter as cl
from app import quantities as Q
from app.schema import Entity, Proposal, QuantityConstraint

REPO = Path(__file__).resolve().parents[1]
BFO_PATH = REPO / "ontology" / "bfo.owl"


@pytest.mark.parametrize("text,expect", [
    ("an unmanned aircraft weighing less than 55 pounds on takeoff", [("lt", 55, None, "pound")]),
    ("Weighs 0.55 pounds or less on takeoff", [("le", 0.55, None, "pound")]),
    ("may not exceed 87 knots (100 miles per hour)", [("le", 87, None, "knot")]),
    ("no less than 3 statute miles from the control station", [("ge", 3, None, "statute mile")]),
    ("No later than 10 calendar days after an operation", [("le", 10, None, "calendar day")]),
    ("within the previous 24 calendar months", [("le", 24, None, "calendar month")]),
    ("does not exceed $500", [("le", 500, None, "US dollar")]),
    ("Be at least 16 years of age", [("ge", 16, None, "year")]),
    ("a daily dose not exceeding 4 g", [("le", 4, None, "gram")]),
    ("patients aged between 18 and 65 years", [("range", 18, 65, "year")]),
    ("store at 2–8 °C", [("range", 2, 8, "degree Celsius")]),
    ("a tolerance of at most 0.05 mm", [("le", 0.05, None, "millimeter")]),
    ("fines of up to €20 000 000", [("le", 20_000_000, None, "euro")]),
    ("Section 107.31 applies; see the 2019 report", []),
])
def test_parse_across_genres(text, expect):
    got = [(q.comparator, q.value, q.value_high, q.unit) for q in Q.parse(text)]
    assert got == [(c, float(v), (float(h) if h is not None else None), u) for c, v, h, u in expect]


def test_unit_property_names():
    assert Q.unit_property("pound") == ("hasValueInPounds", "has value in pounds")
    assert Q.unit_property("calendar day") == ("hasValueInCalendarDays", "has value in calendar days")
    assert Q.unit_property("foot")[1] == "has value in feet"


def _small_ua(defined=True, with_bound=True):
    return Proposal(session_id="t", utterance="Small unmanned aircraft means ...", entities=[
        Entity(label="unmanned aircraft", iri_suggestion="working:UnmannedAircraft",
               bfo_type="BFO_0000030", bfo_label="object", kind="class", rationale="t",
               definition="An object that is an aircraft operated without a human on board.",
               source_span="an aircraft operated without the possibility of direct human intervention"),
        Entity(label="small unmanned aircraft", iri_suggestion="working:SmallUnmannedAircraft",
               bfo_type="BFO_0000030", bfo_label="object", kind="class",
               parent_class="working:UnmannedAircraft", rationale="t", defined=defined,
               definition="An unmanned aircraft weighing less than 55 pounds on takeoff.",
               source_span="Small unmanned aircraft means an unmanned aircraft weighing less than 55 pounds on takeoff",
               quantity_constraints=[QuantityConstraint(quality="takeoff weight", comparator="lt",
                                                        value=55, unit="pounds")] if with_bound else []),
    ])


def test_lint_flags_unencoded_bound_and_undefined_definition():
    rep = cl.lint(_small_ua(defined=False, with_bound=False))
    rules = {v.rule for v in rep.violations}
    assert "PC-19" in rules and "PC-20" in rules
    v19 = next(v for v in rep.violations if v.rule == "PC-19")
    assert "55" in v19.suggested_rewrite and "pound" in v19.suggested_rewrite
    rep_ok = cl.lint(_small_ua())
    assert not {v.rule for v in rep_ok.violations} & {"PC-19", "PC-20"}


@pytest.fixture()
def manager(tmp_path):
    pytest.importorskip("owlready2")
    if not BFO_PATH.exists():
        pytest.skip("ontology/bfo.owl missing (scripts/download_bfo.py)")
    from app.ontology_manager import OntologyManager
    return OntologyManager(bfo_path=BFO_PATH, working_path=tmp_path / "working.owl")


def _datatype_facets(mgr, cls_local):
    from owlready2 import ConstrainedDatatype, Restriction, And
    cls = next(c for c in mgr.working.classes() if c.name == cls_local)
    found = []

    def walk(x):
        if isinstance(x, ConstrainedDatatype):
            found.append({k: v for k, v in vars(x).items() if k in ("max_exclusive", "max_inclusive",
                                                                     "min_exclusive", "min_inclusive") and v is not None})
        elif isinstance(x, Restriction):
            walk(x.value)
        elif isinstance(x, And):
            for m in x.Classes:
                walk(m)
    for e in list(cls.is_a) + list(cls.equivalent_to):
        walk(e)
    return cls, found


def test_write_path_bound_and_equivalence_and_classification(manager):
    import owlready2 as o
    manager.commit_proposal(_small_ua())
    cls, facets = _datatype_facets(manager, "SmallUnmannedAircraft")
    assert {"max_exclusive": 55.0} in facets
    assert cls.equivalent_to, "defined class must carry an equivalence"
    prop = manager.world[manager.working.base_iri + "hasValueInPounds"] or \
        next(p for p in manager.working.data_properties() if p.name == "hasValueInPounds")
    weight = next(c for c in manager.working.classes() if "takeoff weight" in [str(l) for l in c.label])
    ua = next(c for c in manager.working.classes() if c.name == "UnmannedAircraft")
    bearer_of = manager.world["http://purl.obolibrary.org/obo/BFO_0000196"]
    with manager.working:
        light, heavy = ua("light_drone"), ua("heavy_drone")
        w1, w2 = weight("w_light"), weight("w_heavy")
        setattr(w1, prop.python_name, 2.0)
        setattr(w2, prop.python_name, 60.0)
        getattr(light, bearer_of.python_name).append(w1)
        getattr(heavy, bearer_of.python_name).append(w2)
        o.sync_reasoner_hermit(manager.world, infer_property_values=False, debug=0)
    assert cls in light.INDIRECT_is_a
    assert cls not in heavy.INDIRECT_is_a


def test_dry_run_leaves_no_trace(manager):
    before = {c.name for c in manager.working.classes()} | {p.name for p in manager.working.data_properties()}
    ok, _ = manager.check_consistency_dry_run(_small_ua())
    assert ok
    after = {c.name for c in manager.working.classes()} | {p.name for p in manager.working.data_properties()}
    assert after == before
