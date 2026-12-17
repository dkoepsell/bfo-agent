"""Make degraded copies of the reference that reproduce known pipeline limits,
to check that scripts/precision_scorecard.py penalizes each one.

    python -m evaluation.legal.cfr107.degrade OUTDIR

Each profile applies one failure the current code would produce on Part 107
(see SPEC-cfr-precision.md), and 'pipeline_today' applies them all:

  no_equivalence     "X means Y" encoded as subClassOf only (llm_proposer emits
                     no owl:equivalentClass)
  no_datatypes       numeric limits left in prose (no module writes a datatype
                     restriction)
  collapsed_locators every citation reads "sec_107" (legal_source splits every
                     "§ 107.N" heading to the same locator)
  no_provisions      no section-level legal content (follows from the above)
  misattributed      'serious injury' given the AIS reading and credited to
                     14 CFR 107.3, which does not define it
  pipeline_today     all of the above except 'misattributed'
"""
from __future__ import annotations

import sys
from pathlib import Path

import rdflib
from rdflib import OWL, RDF, RDFS, BNode, Literal, URIRef
from rdflib.collection import Collection

HERE = Path(__file__).resolve().parent
REF = HERE / "reference" / "p107.ttl"
OBO = "http://purl.obolibrary.org/obo/"
DCT_SOURCE = URIRef("http://purl.org/dc/terms/source")
DCT_ID = URIRef("http://purl.org/dc/terms/identifier")
P107 = "https://w3id.org/lof/p107/"


def no_equivalence(g):
    for c, e in list(g.subject_objects(OWL.equivalentClass)):
        g.remove((c, OWL.equivalentClass, e))
        members = list(Collection(g, g.value(e, OWL.intersectionOf))) if g.value(e, OWL.intersectionOf) else [e]
        for m in members:
            g.add((c, RDFS.subClassOf, m))


def _restriction_has_datatype(g, node, depth=0):
    if depth > 6 or not isinstance(node, BNode):
        return False
    if (node, OWL.onDatatype, None) in g:
        return True
    for p in (OWL.someValuesFrom, OWL.allValuesFrom):
        if _restriction_has_datatype(g, g.value(node, p), depth + 1):
            return True
    for lst in g.objects(node, OWL.intersectionOf):
        if any(_restriction_has_datatype(g, m, depth + 1) for m in Collection(g, lst)):
            return True
    return False


def no_datatypes(g):
    for c, r in list(g.subject_objects(RDFS.subClassOf)):
        if _restriction_has_datatype(g, r):
            g.remove((c, RDFS.subClassOf, r))
    for c, e in list(g.subject_objects(OWL.equivalentClass)):
        if _restriction_has_datatype(g, e):
            g.remove((c, OWL.equivalentClass, e))
    for lst_owner, lst in list(g.subject_objects(OWL.intersectionOf)):
        items = list(Collection(g, lst))
        keep = [m for m in items if not _restriction_has_datatype(g, m)]
        if len(keep) != len(items):
            g.remove((lst_owner, OWL.intersectionOf, lst))
            new = BNode()
            Collection(g, new, keep)
            g.add((lst_owner, OWL.intersectionOf, new))


def collapsed_locators(g):
    for s, o in list(g.subject_objects(DCT_SOURCE)):
        g.remove((s, DCT_SOURCE, o))
        g.add((s, DCT_SOURCE, Literal("sec_107")))
    for s, o in list(g.subject_objects(DCT_ID)):
        if str(o).startswith("14 CFR 107."):
            g.remove((s, DCT_ID, o))
            g.add((s, DCT_ID, Literal("sec_107")))


def no_provisions(g):
    for s in list(g.subjects(RDF.type, OWL.NamedIndividual)):
        if str(s).startswith(P107 + "P107_s") or str(s).startswith(P107 + "P107_cite"):
            for t in list(g.triples((s, None, None))) + list(g.triples((None, None, s))):
                g.remove(t)


def misattributed(g):
    c = URIRef(P107 + "P107_misattributed_serious_injury")
    g.add((c, RDF.type, OWL.Class))
    g.add((c, RDFS.label, Literal("serious injury", lang="en")))
    g.add((c, RDFS.subClassOf, URIRef(OBO + "BFO_0000040")))
    g.add((c, URIRef(OBO + "IAO_0000115"), Literal("An injury that qualifies as Level 3 or higher on the Abbreviated Injury Scale.", lang="en")))
    g.add((c, DCT_SOURCE, Literal("14 CFR 107.3")))


PROFILES = {
    "no_equivalence": [no_equivalence],
    "no_datatypes": [no_datatypes],
    "collapsed_locators": [collapsed_locators],
    "no_provisions": [no_provisions],
    "misattributed": [misattributed],
    "pipeline_today": [no_datatypes, no_equivalence, collapsed_locators, no_provisions],
}


def main(argv=None) -> int:
    out = Path((argv or sys.argv[1:] or ["/tmp/cfr107-degraded"])[0])
    out.mkdir(parents=True, exist_ok=True)
    for name, steps in PROFILES.items():
        g = rdflib.Graph().parse(REF)
        for f in steps:
            f(g)
        g.serialize(str(out / f"{name}.ttl"), format="turtle")
        print(out / f"{name}.ttl")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
