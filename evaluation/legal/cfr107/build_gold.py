"""Build the Part 107 gold files from the hand-built reference ontology.

    python -m evaluation.legal.cfr107.build_gold

Writes two files next to this script:

gold.json        the format ``scripts/extraction_scorecard.py --gold`` reads:
                 classes with their BFO category, and the subClassOf and
                 BFO/RO/LOF-property axioms between named classes.
gold_legal.json  what ``scripts/precision_scorecard.py`` scores: provisions,
                 definitions and where they come from, numeric limits,
                 legal positions, roles, legal acts, cross-references,
                 competency tests and cross-act contradictions.

The reference is ``reference/p107.ttl`` (BFO 2020 + LOF ODP-001 to 004),
regulatory text as of 16 Dec 2026, every numeric limit checked against eCFR.
Everything curated by hand is in this file, so a reviewer can see and
change it.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import rdflib
from rdflib import OWL, RDF, RDFS, BNode, URIRef

HERE = Path(__file__).resolve().parent
REF = HERE / "reference" / "p107.ttl"
OBO = "http://purl.obolibrary.org/obo/"
LOF = "https://w3id.org/lof/"
P107 = "https://w3id.org/lof/p107/"
DCT_SOURCE = URIRef("http://purl.org/dc/terms/source")

BFO = {  # BFO 2020 ids used as categories in gold.json
    "BFO_0000001": "entity", "BFO_0000002": "continuant", "BFO_0000003": "occurrent",
    "BFO_0000004": "independent continuant", "BFO_0000040": "material entity",
    "BFO_0000030": "object", "BFO_0000027": "object aggregate", "BFO_0000024": "fiat object part",
    "BFO_0000141": "immaterial entity", "BFO_0000029": "site", "BFO_0000020": "specifically dependent continuant",
    "BFO_0000019": "quality", "BFO_0000017": "realizable entity", "BFO_0000023": "role",
    "BFO_0000016": "disposition", "BFO_0000034": "function", "BFO_0000031": "generically dependent continuant",
    "BFO_0000015": "process", "BFO_0000035": "process boundary", "BFO_0000008": "temporal region",
    "BFO_0000038": "one-dimensional temporal region",
}
# LOF classes, mapped to the BFO category they fall under, so gold.json
# can carry a BFO id for classes whose parent is an LOF class.
LOF_BFO = {
    "ODP001_0001000": "BFO_0000015", "ODP001_0001001": "BFO_0000031", "ODP001_0001002": "BFO_0000040",
    "ODP001_0001003": "BFO_0000015", "ODP001_0001005": "BFO_0000031", "ODP001_0001006": "BFO_0000031",
    "ODP001_0001007": "BFO_0000031", "ODP002_0001000": "BFO_0000023", "ODP002_0001002": "BFO_0000015",
    "ODP002_0001003": "BFO_0000015", "ODP003_0001000": "BFO_0000023", "ODP003_0001001": "BFO_0000023",
    "ODP003_0001002": "BFO_0000023", "ODP003_0001005": "BFO_0000023",
}
LOF_KIND = {"ODP003_0001002": "duty", "ODP003_0001005": "power", "ODP003_0001001": "claim"}

# ---------------------------------------------------------------- curated
# Alternate labels an extractor may reasonably use for the same class.
ALIASES = {
    "small unmanned aircraft": ["small UA", "small drone"],
    "unmanned aircraft": ["UA", "drone", "unmanned aerial vehicle"],
    "small unmanned aircraft system": ["small UAS", "sUAS"],
    "remote pilot in command role": ["remote pilot in command", "RPIC"],
    "person manipulating the controls role": ["person manipulating the controls"],
    "visual observer role": ["visual observer"],
    "small UAS flight operation": ["small UAS operation", "operation of a small unmanned aircraft"],
    "visual line of sight operation": ["visual line of sight aircraft operation"],
    "remote pilot certificate with a small UAS rating": ["remote pilot certificate"],
    "certificate of waiver": ["waiver"],
    "declaration of compliance": ["DOC"],
}

# Definitions: term -> where the text defines it. "undefined" means Part 107
# uses the term without defining it; an extractor must not attribute a
# definition of it to Part 107.
DEFINITIONS = [
    {"term": "control station", "source": "14 CFR 107.3", "form": "means"},
    {"term": "corrective lenses", "source": "14 CFR 107.3", "form": "means"},
    {"term": "declaration of compliance", "source": "14 CFR 107.3", "form": "means"},
    {"term": "small unmanned aircraft", "source": "14 CFR 107.3", "form": "means", "equivalence": True},
    {"term": "small unmanned aircraft system", "source": "14 CFR 107.3", "form": "means"},
    {"term": "unmanned aircraft", "source": "14 CFR 107.3", "form": "means"},
    {"term": "visual observer", "source": "14 CFR 107.3", "form": "means"},
    {"term": "civil twilight", "source": "14 CFR 107.29(c)", "form": "means"},
    {"term": "night", "source": "14 CFR 1.1", "form": "means", "note": "defined outside Part 107"},
    {"term": "serious injury", "source": "undefined",
     "note": "Part 107 uses the term (107.9) without defining it; AIS Level 3 comes from AC 107-2A, which is guidance. 49 CFR 830.2 defines it differently."},
]

# Numeric limits, each checked against eCFR on 16 Dec 2026.
# comparator: lt, le, gt, ge; the facet an OWL encoding should use is given.
NUMERIC = [
    {"term": "small unmanned aircraft", "quality": "takeoff weight", "comparator": "lt", "value": 55, "unit": "pound", "section": "14 CFR 107.3"},
    {"term": "Category 1 eligible small unmanned aircraft", "quality": "takeoff weight", "comparator": "le", "value": 0.55, "unit": "pound", "section": "14 CFR 107.110(a)(1)"},
    {"term": "Category 2 eligible small unmanned aircraft", "quality": "impact energy transfer", "comparator": "le", "value": 11, "unit": "foot-pound", "section": "14 CFR 107.120(a)(1)"},
    {"term": "Category 3 eligible small unmanned aircraft", "quality": "impact energy transfer", "comparator": "le", "value": 25, "unit": "foot-pound", "section": "14 CFR 107.130(a)(1)"},
    {"term": "operating limitations", "quality": "groundspeed", "comparator": "le", "value": 87, "unit": "knot", "section": "14 CFR 107.51(a)"},
    {"term": "operating limitations", "quality": "altitude above ground level", "comparator": "le", "value": 400, "unit": "foot", "section": "14 CFR 107.51(b)"},
    {"term": "operating limitations", "quality": "flight visibility", "comparator": "ge", "value": 3, "unit": "statute mile", "section": "14 CFR 107.51(c)"},
    {"term": "operating limitations", "quality": "vertical distance below cloud", "comparator": "ge", "value": 500, "unit": "foot", "section": "14 CFR 107.51(d)(1)"},
    {"term": "operating limitations", "quality": "horizontal distance from cloud", "comparator": "ge", "value": 2000, "unit": "foot", "section": "14 CFR 107.51(d)(2)"},
    {"term": "anti-collision lighting", "quality": "visibility", "comparator": "ge", "value": 3, "unit": "statute mile", "section": "14 CFR 107.29(a)(2)"},
    {"term": "safety event reporting", "quality": "reporting period", "comparator": "le", "value": 10, "unit": "calendar day", "section": "14 CFR 107.9"},
    {"term": "reportable property damage", "quality": "repair cost or fair market value", "comparator": "gt", "value": 500, "unit": "US dollar", "section": "14 CFR 107.9(b)"},
    {"term": "aeronautical knowledge recency", "quality": "recency period", "comparator": "le", "value": 24, "unit": "calendar month", "section": "14 CFR 107.65"},
    {"term": "change of address", "quality": "notification period", "comparator": "le", "value": 30, "unit": "day", "section": "14 CFR 107.77(c)"},
    {"term": "remote pilot certificate eligibility", "quality": "age", "comparator": "ge", "value": 16, "unit": "year", "section": "14 CFR 107.61(a)"},
    {"term": "civil twilight", "quality": "duration before sunrise or after sunset", "comparator": "eq", "value": 30, "unit": "minute", "section": "14 CFR 107.29(c)"},
]

# Defined (equivalence) classes the reference proves useful in competency tests.
EQUIVALENCES = ["small unmanned aircraft", "Category 1 eligible small unmanned aircraft",
                "Category 2 eligible small unmanned aircraft", "Category 3 eligible small unmanned aircraft",
                "Category 4 eligible small unmanned aircraft", "night operation", "civil twilight operation",
                "operation over human beings", "beyond visual line of sight operation",
                "operation in controlled airspace", "operation from a moving vehicle"]

CROSS_REFERENCES = [
    {"from": "14 CFR 107.160(d)(2)(ii)", "cites": "14 CFR 107.5(a)", "status": "repealed",
     "by": "90 FR 42517 (effective 3 Nov 2025)", "successor": "14 CFR part 3, subpart D",
     "expect": "flagged as a citation to content not in force"},
    {"from": "14 CFR 107.3", "cites": "14 CFR 1.1", "status": "in force",
     "expect": "resolved; priority clause recorded (107.3 controls over 1.1 for this part)"},
]

# Reasoner competency tests. Each builds a small ABox from labels in the
# run under test; 'expect' is a class label the individual must (or must
# not) be inferred to belong to.
COMPETENCY = [
    {"id": "CQ1", "question": "Is a 2.0 lb unmanned aircraft a small unmanned aircraft?",
     "individual": {"type": "unmanned aircraft", "quality": {"type": "takeoff weight", "value": 2.0, "unit": "pound"}},
     "expect": {"small unmanned aircraft": True}},
    {"id": "CQ2", "question": "Is a 60 lb unmanned aircraft a small unmanned aircraft?",
     "individual": {"type": "unmanned aircraft", "quality": {"type": "takeoff weight", "value": 60, "unit": "pound"}},
     "expect": {"small unmanned aircraft": False}},
    {"id": "CQ3", "question": "Is a flight that occurs during night a night operation?",
     "individual": {"type": "small UAS flight operation", "relation": {"label": "occurs during", "filler_type": "night"}},
     "expect": {"night operation": True}},
    {"id": "CQ4", "question": "Can one operation be both VLOS and BVLOS?",
     "individual": {"types": ["visual line of sight operation", "beyond visual line of sight operation"]},
     "expect": {"_inconsistent": True}},
]

CONTRADICTIONS = [
    {"id": "KB2-serious-injury", "kernel": "K-B2", "locus": "Triggering facts (MLC node 4)",
     "term": "serious injury", "between": ["14 CFR 107.9", "49 CFR 830.5"],
     "readings": {"FAA": "AIS Level 3 or higher (AC 107-2A, guidance)", "NTSB": "49 CFR 830.2, five criteria"},
     "witness": "closed forearm fracture, AIS 2, not hospitalized beyond 48 h",
     "requires_sources": ["14cfr107", "49cfr830_2", "49cfr830_5"]},
]

ROLES = ["remote pilot in command role", "person manipulating the controls role", "visual observer role",
         "remote pilot certificate holder role", "small UAS owner role", "small UAS operator role",
         "declaration of compliance holder role", "certificate of waiver holder role"]
ACTS = ["RPIC designation act", "remote pilot certificate issuance", "certificate surrender",
        "certificate suspension or revocation", "declaration of compliance submission",
        "declaration of compliance acceptance", "declaration of compliance rescission",
        "waiver issuance", "ATC authorization grant", "safety event report submission"]


# ---------------------------------------------------------------- helpers
def short(u) -> str:
    return str(u).rsplit("/", 1)[-1].rsplit("#", 1)[-1]


def bfo_category(g, c, seen=None) -> str | None:
    """Most specific BFO id above c, walking named parents and LOF classes."""
    seen = seen or set()
    for p in g.objects(c, RDFS.subClassOf):
        if not isinstance(p, URIRef) or p in seen:
            continue
        seen.add(p)
        s = short(p)
        if s in BFO:
            return s
        if s in LOF_BFO:
            return LOF_BFO[s]
        r = bfo_category(g, p, seen)
        if r:
            return r
    for e in g.objects(c, OWL.equivalentClass):
        for lst in g.objects(e, OWL.intersectionOf):
            for m in rdflib.collection.Collection(g, lst):
                if isinstance(m, URIRef):
                    s = short(m)
                    if s in BFO:
                        return s
                    if s in LOF_BFO:
                        return LOF_BFO[s]
                    r = bfo_category(g, m, seen)
                    if r:
                        return r
    return None


def lab(g, u) -> str:
    v = g.value(u, RDFS.label)
    return str(v) if v is not None else short(u)


def main() -> int:
    g = rdflib.Graph().parse(REF)
    classes = [c for c in g.subjects(RDF.type, OWL.Class) if str(c).startswith(P107)]
    gold_classes, gold_axioms, positions = [], [], []
    for c in sorted(classes, key=lambda x: lab(g, x)):
        name = lab(g, c)
        entry = {"label": name}
        cat = bfo_category(g, c)
        if cat:
            entry["bfo"] = cat
        if name in ALIASES:
            entry["aliases"] = ALIASES[name]
        src = g.value(c, DCT_SOURCE)
        if src:
            entry["source"] = str(src)
        gold_classes.append(entry)
        for p in g.objects(c, RDFS.subClassOf):
            if isinstance(p, URIRef):
                gold_axioms.append({"subject": name, "property": "subClassOf",
                                    "filler": BFO.get(short(p)) or lab(g, p)})
            elif isinstance(p, BNode):
                prop, filler = g.value(p, OWL.onProperty), g.value(p, OWL.someValuesFrom)
                if isinstance(filler, URIRef) and prop is not None and str(prop).startswith(OBO):
                    gold_axioms.append({"subject": name, "property": short(prop), "filler": lab(g, filler)})
        # positions: classes under an LOF position class
        for p in g.objects(c, RDFS.subClassOf):
            if isinstance(p, URIRef) and short(p) in LOF_KIND:
                holder = grounded = None
                for r in g.objects(c, RDFS.subClassOf):
                    if not isinstance(r, BNode):
                        continue
                    prop = short(g.value(r, OWL.onProperty) or "")
                    if prop == "ODP003_0001100":
                        inner = g.value(r, OWL.someValuesFrom)
                        role = g.value(inner, OWL.someValuesFrom) if inner is not None else None
                        holder = lab(g, role) if role is not None else None
                    if prop == "ODP003_0001101":
                        grounded = str(g.value(g.value(r, OWL.hasValue), URIRef("http://purl.org/dc/terms/identifier")))
                positions.append({"label": name, "kind": LOF_KIND[short(p)], "holder_role": holder,
                                  "grounded_in": grounded, "source": str(src) if src else None})
    provisions = []
    for s in g.subjects(URIRef("http://purl.org/dc/terms/identifier"), None):
        ident = str(g.value(s, URIRef("http://purl.org/dc/terms/identifier")))
        if ident == "14 CFR 107":
            continue
        status = "repealed" if ident == "14 CFR 107.5" else "in force"
        title = re.sub(r"^14 CFR 107\.\d+ \((.*)\)$", r"\1", lab(g, s))
        provisions.append({"id": ident, "title": title, "status": status})
    provisions.sort(key=lambda p: float(p["id"].split("107.")[1]))

    gold = {"_about": "Part 107 gold for scripts/extraction_scorecard.py --gold, built from "
                      "reference/p107.ttl by build_gold.py. Do not edit by hand; edit the reference.",
            "source": "14 CFR Part 107 (eCFR, current 16 Dec 2026)",
            "classes": gold_classes, "axioms": gold_axioms}
    legal = {"_about": "Legal-precision gold for scripts/precision_scorecard.py, built by build_gold.py. "
                       "Curated lists live in build_gold.py.",
             "act": {"id": "14 CFR 107", "title": "Small Unmanned Aircraft Systems", "kind": "regulation"},
             "provisions": provisions, "definitions": DEFINITIONS, "numeric_limits": NUMERIC,
             "equivalences": EQUIVALENCES, "positions": positions, "roles": ROLES, "acts": ACTS,
             "cross_references": CROSS_REFERENCES, "competency": COMPETENCY,
             "contradictions": CONTRADICTIONS, "aliases": ALIASES}
    (HERE / "gold.json").write_text(json.dumps(gold, indent=1, ensure_ascii=False), encoding="utf-8")
    (HERE / "gold_legal.json").write_text(json.dumps(legal, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"gold.json: {len(gold_classes)} classes, {len(gold_axioms)} axioms")
    print(f"gold_legal.json: {len(provisions)} provisions, {len(DEFINITIONS)} definitions, "
          f"{len(NUMERIC)} numeric limits, {len(positions)} positions, {len(COMPETENCY)} competency tests")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
