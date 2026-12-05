"""Live UML view (app/live_uml.py): revision bookkeeping on commit, snapshot
parsing, the focus subgraph, and rendering through the vendored owl2uml."""
import threading
from pathlib import Path

import pytest

from app import live_uml
from app.ontology_manager import CommitCoherenceError, OntologyManager
from app.schema import Entity, Proposal, Relation

REPO = Path(__file__).resolve().parents[1]
BFO_PATH = REPO / "ontology" / "bfo.owl"
W = "http://davidkoepsell.com/bfo-agent/working#"


@pytest.fixture
def manager(tmp_path):
    pytest.importorskip("owlready2")
    if not BFO_PATH.exists():
        pytest.skip("bfo.owl not present")
    return OntologyManager(bfo_path=BFO_PATH, working_path=tmp_path / "working.owl")


def _cls(label, bfo, parent=None):
    return Entity(label=label, iri_suggestion=f"working:{label}", kind="class",
                  bfo_type=bfo, bfo_label="x", parent_class=parent, rationale="t")


def _commit_duty_chain(mgr):
    mgr.commit_proposal(Proposal(session_id="t", utterance="A person is a material entity.",
                                 entities=[_cls("Person", "BFO_0000040")]))
    mgr.commit_proposal(Proposal(
        session_id="t", utterance="A duty is a disposition borne by a person.",
        entities=[_cls("Duty", "BFO_0000016")],
        relations=[Relation(s="working:Duty", p="bfo:BFO_0000197", o="working:Person",
                            rationale="t", quantifier="some")]))
    mgr.commit_proposal(Proposal(
        session_id="t", utterance="A payment duty is a duty.",
        entities=[_cls("PaymentDuty", "BFO_0000016", parent="working:Duty")]))


def test_commit_bumps_revision_and_records_touched(manager):
    before = manager.revision
    _commit_duty_chain(manager)
    assert manager.revision == before + 3
    last = manager.recent_touched[-1]
    assert last["revision"] == manager.revision
    assert "PaymentDuty" in last["frags"] and "Duty" in last["frags"]
    assert last["text"] == "A payment duty is a duty."


def test_rejected_commit_leaves_revision_alone(manager):
    manager.commit_proposal(Proposal(session_id="t", utterance="u",
                                     entities=[_cls("Force", "BFO_0000019")]))
    rev = manager.revision
    straddle = Proposal(session_id="t", utterance="u", relations=[
        Relation(s="working:Force", p="rdfs:subClassOf", o="bfo:BFO_0000016", rationale="t")])
    with pytest.raises(CommitCoherenceError):
        manager.commit_proposal(straddle)
    assert manager.revision == rev
    assert len(manager.recent_touched) == 1


def test_snapshot_drops_malformed_iris():
    nt = (b'<http://x/a> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> '
          b'<http://www.w3.org/2002/07/owl#Class> .\n'
          b'<http://x/a b> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> '
          b'<http://www.w3.org/2002/07/owl#Class> .\n'
          b'<http://x/a> <http://www.w3.org/2000/01/rdf-schema#label> "a <b> c" .\n')
    g = live_uml.parse_snapshot(nt)
    assert len(g) == 2 and g.dropped_triples == 1


def test_focus_subgraph_keeps_superclass_chain(manager):
    _commit_duty_chain(manager)
    _rev, nt, _recent = live_uml.snapshot(manager, threading.Lock())
    g = live_uml.parse_snapshot(nt)
    from rdflib import RDFS, URIRef
    seeds = live_uml.resolve_frags(g, ["PaymentDuty"])
    assert seeds == {URIRef(W + "PaymentDuty")}
    sub, core = live_uml.focus_subgraph(g, seeds, neighbours=0)
    assert (URIRef(W + "PaymentDuty"), RDFS.subClassOf, URIRef(W + "Duty")) in sub
    # Duty's chain to BFO disposition is drawn too
    assert any(str(o).endswith("BFO_0000016") for o in sub.objects(URIRef(W + "Duty"), RDFS.subClassOf))
    # Person is not a superclass and was not asked for at 0 hops
    assert (URIRef(W + "Person"), None, None) not in sub


def test_render_marks_recent_classes(manager):
    pytest.importorskip("networkx")
    _commit_duty_chain(manager)
    _rev, nt, recent = live_uml.snapshot(manager, threading.Lock())
    out = live_uml.render(nt, recent, mode="auto", recent_n=1, bfo_path=BFO_PATH)
    assert out["mode"] == "full" and out["svg"].lstrip().startswith(("<?xml", "<svg"))
    hits = {f["label"]: f for f in out["focus"]}
    assert set(hits) >= {"PaymentDuty", "Duty"}
    if out["engine"] == "graphviz":
        node = hits["PaymentDuty"]["node"]
        assert f'id="{node}"' in out["svg"]
        # BFO terms carry BFO's own labels, not their numeric ids
        assert "inheres in" in out["svg"]


def test_large_ontology_without_commits_draws_nothing(monkeypatch, manager):
    _commit_duty_chain(manager)
    _rev, nt, _recent = live_uml.snapshot(manager, threading.Lock())
    monkeypatch.setattr(live_uml, "FULL_MAX_CLASSES", 1)
    out = live_uml.render(nt, [], mode="auto")
    assert out["mode"] == "empty" and out["svg"] is None


def test_routes(manager, monkeypatch):
    pytest.importorskip("flask")
    from flask import Flask
    _commit_duty_chain(manager)
    app = Flask(__name__)
    lock = threading.Lock()

    def resolve(name):
        if name not in (None, "demo"):
            raise KeyError(name)
        return manager, "demo"

    monkeypatch.setattr(live_uml, "MIN_INTERVAL_S", 0)
    live_uml.register(app, resolve, lock)
    c = app.test_client()
    r = c.get("/graph/uml?recent=2")
    assert r.status_code == 200, r.get_json()
    d = r.get_json()
    assert d["ontology"] == "demo" and d["revision"] == manager.revision
    assert d["latest_commit"]["text"] == "A payment duty is a duty."
    assert c.get("/graph/uml?ontology=nope").status_code == 404
    svg = c.get("/graph/uml.svg")
    assert svg.status_code == 200 and svg.mimetype == "image/svg+xml"
