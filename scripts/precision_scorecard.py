#!/usr/bin/env python3
"""precision_scorecard.py: content precision of a bfo-agent run against a gold set.

Domain-general. A gold file (JSON) describes one source: its units
(sections, articles, chapters, numbered paragraphs), defined terms and
where they are defined, measured bounds, defined classes, reasoner
competency tests and, for legal sources, positions, roles, acts and
cross-references. Each section below runs only when the gold file has it,
so the same scorer grades a regulation, a scientific paper or a standard.
The first gold set is 14 CFR Part 107 (evaluation/legal/cfr107/).

The extraction scorecard (scripts/extraction_scorecard.py) asks whether a run
is well formed and how many gold classes and axioms it recovers. This script
asks the questions that decide whether a legal ontology is *precise*, the
ones a hand-built LOF ontology answers and a careless extraction does not:

  units           is every unit of the source (section, article, chapter) present,
                  with its status (in force, repealed) where the gold gives one?
  definitions     is each defined term defined, from the right section, and is
                  a term the act leaves undefined left undefined (not given a
                  definition the act does not contain)?
  equivalence     are "X means Y" definitions encoded as equivalences, so the
                  reasoner can classify instances?
  numeric         is each numeric limit (55 lb, 87 knots, 10 days ...) encoded
                  as a datatype restriction with the right value and facet?
  positions       is each duty and power present under the LOF position class,
                  held by the right role and grounded in the right section?
  roles, acts     are the roles and legal acts present under LOF classes?
  attribution     does the section each class cites actually contain the term?
                  (needs --source; catches a definition credited to the wrong
                  section)
  cross_refs      are citations to repealed content flagged?
  competency      reasoner tests: does the run classify a 2 lb drone as a small
                  unmanned aircraft and reject a 60 lb one? (needs --reasoner)
  contradictions  does a multi-title run surface the known cross-act defects?

Report only. Usage:

    python scripts/precision_scorecard.py run.owl \\
        --gold evaluation/legal/cfr107/gold_legal.json \\
        [--source evaluation/legal/cfr107/sources/14cfr107.txt] \\
        [--with ontology/kernels/lof/*.owl ...] [--reasoner] \\
        [--json card.json] [--fail-on "numeric.value_recall<0.9"]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

import rdflib
from rdflib import OWL, RDF, RDFS, XSD, BNode, Literal, URIRef
from rdflib.collection import Collection

ROOT = Path(__file__).resolve().parent.parent
OBO = "http://purl.obolibrary.org/obo/"
LOF = "https://w3id.org/lof/"
SKOS_ALT = URIRef("http://www.w3.org/2004/02/skos/core#altLabel")
IAO_DEF = URIRef(OBO + "IAO_0000115")
IAO_DEF_SRC = URIRef(OBO + "IAO_0000119")
DCT_SOURCE = URIRef("http://purl.org/dc/terms/source")
DCT_ID = URIRef("http://purl.org/dc/terms/identifier")
META = "http://davidkoepsell.com/bfo-agent/meta#"
CITE_PROPS = [IAO_DEF_SRC, DCT_SOURCE, DCT_ID, URIRef(META + "locator"),
              URIRef(META + "sourceLocator"), URIRef(META + "sourceSpan"), RDFS.comment]
LOF_KIND = {"duty": "ODP003_0001002", "power": "ODP003_0001005", "claim": "ODP003_0001001"}
LOF_ROLE, LOF_ACT = "ODP002_0001000", "ODP001_0001000"
# LOF classes that are kinds of legal act or legal role (so a run need not
# import LOF for the scorer to see the subsumption)
LOF_ACTS = {"ODP001_0001000", "ODP001_0001003", "ODP002_0001001", "ODP002_0001002", "ODP002_0001003"}
LOF_ROLES = {"ODP002_0001000"}
# a violation class encodes the complement of a limit, so its facet is the dual
DUAL = {"maxInclusive": "minExclusive", "maxExclusive": "minInclusive",
        "minInclusive": "maxExclusive", "minExclusive": "maxInclusive"}
HELD_BY, GROUNDED_IN = LOF + "ODP003_0001100", LOF + "ODP003_0001101"
BEARER_OF = {OBO + "BFO_0000196", OBO + "RO_0000053"}
FACET = {"lt": "maxExclusive", "le": "maxInclusive", "gt": "minExclusive", "ge": "minInclusive"}
HEADING_RX = re.compile(r"(?m)^\s*(?:§+|Section|SECTION|Sec\.|Article|ARTICLE|Art\.|Chapter|CHAPTER|Rule|RULE)\s*([0-9][\w.\-:]*)")


def unit_key(ident: str) -> str:
    """The token a citation must contain to cite this unit: the gold entry's
    own 'key', else the last token of its id ('14 CFR 107.31' -> '107.31',
    'GDPR Art. 4' -> '4' is too short, so give such golds an explicit key)."""
    tok = (ident or "").replace("§", " ").split()
    return tok[-1].rstrip(".") if tok else ""


def cites(texts, key: str) -> bool:
    if not key:
        return False
    rx = re.compile(r"(?<![\w.])" + re.escape(key) + r"(?![\w])")
    return any(rx.search(t or "") for t in texts)


# ---------------------------------------------------------------- helpers
def norm(s: str) -> str:
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s or "")       # CamelCase -> words
    s = re.sub(r"[_\-]+", " ", s).lower()
    s = re.sub(r"[^a-z0-9.]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def short(u) -> str:
    return str(u).rsplit("#", 1)[-1].rsplit("/", 1)[-1]


def pr(n, d):
    return round(n / d, 4) if d else None


class Run:
    """Index of one run: labels, ancestors, restrictions, citations."""

    def __init__(self, g: rdflib.Graph, aliases: dict[str, list[str]]):
        self.g = g
        self.by_label: dict[str, set] = {}
        ents = set(g.subjects(RDF.type, OWL.Class)) | set(g.subjects(RDF.type, OWL.NamedIndividual)) \
            | set(g.subjects(RDF.type, OWL.ObjectProperty)) | set(g.subjects(RDF.type, OWL.DatatypeProperty))
        self.ents = {e for e in ents if isinstance(e, URIRef)}
        for e in self.ents:
            names = {str(o) for o in g.objects(e, RDFS.label)} | {str(o) for o in g.objects(e, SKOS_ALT)}
            names.add(short(e))
            for n in names:
                for k in self._keys(n):
                    self.by_label.setdefault(k, set()).add(e)
        self.aliases = {norm(k): [norm(a) for a in v] for k, v in aliases.items()}

    @staticmethod
    def _keys(n: str) -> set[str]:
        k = norm(re.sub(r"\s*\(.*?\)\s*$", "", n))   # drop a trailing scope "(14 CFR 107)"
        out = {k}
        if k.endswith(" role"):
            out.add(k[:-5])
        else:
            out.add(k + " role")
        if k.endswith("s") and not k.endswith("ss"):
            out.add(k[:-1])
        return out

    def find(self, label: str, kinds: set | None = None) -> URIRef | None:
        cands = []
        for key in [norm(label)] + self.aliases.get(norm(label), []):
            for k in self._keys(key):
                cands += sorted(self.by_label.get(k, ()), key=str)
        for c in cands:
            if kinds is None or (c, RDF.type, kinds) in self.g:
                return c
        return None

    def label(self, e) -> str:
        v = self.g.value(e, RDFS.label)
        return str(v) if v is not None else short(e)

    def ancestors(self, c) -> set[str]:
        seen, todo = set(), [c]
        while todo:
            x = todo.pop()
            parents = list(self.g.objects(x, RDFS.subClassOf)) + list(self.g.objects(x, RDF.type))
            for e in self.g.objects(x, OWL.equivalentClass):
                for lst in self.g.objects(e, OWL.intersectionOf):
                    parents += [m for m in Collection(self.g, lst) if isinstance(m, URIRef)]
            for p in parents:
                if isinstance(p, URIRef) and p not in seen:
                    seen.add(p)
                    todo.append(p)
        return {short(a) for a in seen}

    def restrictions(self, c):
        """(prop, kind, filler) over subClassOf and equivalence intersections."""
        bodies = [r for r in self.g.objects(c, RDFS.subClassOf) if isinstance(r, BNode)]
        for e in self.g.objects(c, OWL.equivalentClass):
            bodies.append(e)
            for lst in self.g.objects(e, OWL.intersectionOf):
                bodies += [m for m in Collection(self.g, lst) if isinstance(m, BNode)]
        out = []
        for r in bodies:
            p = self.g.value(r, OWL.onProperty)
            for kind, pred in (("some", OWL.someValuesFrom), ("only", OWL.allValuesFrom), ("value", OWL.hasValue)):
                f = self.g.value(r, pred)
                if p is not None and f is not None:
                    out.append((p, kind, f))
        return out

    def citations(self, e) -> list[str]:
        out = []
        for p in CITE_PROPS:
            out += [str(o) for o in self.g.objects(e, p)]
        for p, _, f in self.restrictions(e):
            if str(p) == GROUNDED_IN and isinstance(f, URIRef):
                out += [self.label(f)] + [str(o) for o in self.g.objects(f, DCT_ID)]
        return out


# ---------------------------------------------------------------- sections
def units(run: Run, gold) -> dict:
    texts = []
    for e in run.ents:
        texts += [run.label(e)] + [str(o) for o in run.g.objects(e, DCT_ID)] + run.citations(e)
    want = gold.get("units") or gold.get("provisions") or []
    found = [p for p in want if cites(texts, p.get("key") or unit_key(p["id"]))]
    repealed = [p for p in want if p.get("status", "in force") != "in force"]
    rep_ok = []
    for p in repealed:
        k = p.get("key") or unit_key(p["id"])
        hits = [e for e in run.ents if cites([run.label(e)] + run.citations(e), k)]
        txt = " ".join(" ".join(str(o) for _, _, o in run.g.triples((e, None, None))) for e in hits).lower()
        has_rel = any(short(pp).startswith("ODP005_00011") for e in hits for pp in run.g.predicates(e, None)) or \
            any(short(pp).startswith("ODP005_00011") for e in hits for pp in run.g.predicates(None, e))
        if has_rel or re.search(r"repeal|reserved|removed|not in force|superseded|succeeded", txt):
            rep_ok.append(p["id"])
    return {"recall": pr(len(found), len(want)),
            "missing": [p["id"] for p in want if p not in found],
            "repealed_marked": pr(len(rep_ok), len(repealed)),
            "repealed_unmarked": [p["id"] for p in repealed if p["id"] not in rep_ok]}


def definitions(run: Run, gold) -> dict:
    rows, ok_def, ok_src, misattributed = [], 0, 0, []
    defined = [d for d in gold["definitions"] if d["source"] != "undefined"]
    for d in gold["definitions"]:
        e = run.find(d["term"])
        defs = [str(o) for o in run.g.objects(e, IAO_DEF)] if e is not None else []
        cites_ = run.citations(e) if e is not None else []
        want_key = (d.get("key") or unit_key(d["source"])) if d["source"] != "undefined" else None
        row = {"term": d["term"], "found": e is not None, "has_definition": bool(defs),
               "citations": cites_[:6]}
        if d["source"] == "undefined":
            # a definition credited to the source that does not define the term
            unit_keys = [u.get("key") or unit_key(u["id"]) for u in (gold.get("units") or gold.get("provisions") or [])]
            bad = [c for c in cites_ if any(cites([c], k) for k in unit_keys)]
            if defs and bad:
                misattributed.append({"term": d["term"], "cited": bad, "why": d.get("note", "")})
            row["expected"] = "undefined in this act"
        else:
            row["source_ok"] = cites(cites_, want_key)
            ok_def += bool(defs)
            ok_src += bool(defs) and row["source_ok"]
        rows.append(row)
    undefined = [d for d in gold["definitions"] if d["source"] == "undefined"]
    ok_undef = sum(1 for d in undefined if not any(m["term"] == d["term"] for m in misattributed))
    return {"defined_recall": pr(ok_def, len(defined)),
            "source_accuracy": pr(ok_src + ok_undef, len(defined) + len(undefined)),
            "misattributed": misattributed, "rows": rows}


def equivalence(run: Run, gold) -> dict:
    rows = []
    for t in gold["equivalences"]:
        e = run.find(t, OWL.Class)
        rows.append({"term": t, "found": e is not None,
                     "equivalence": e is not None and (e, OWL.equivalentClass, None) in run.g})
    n = sum(r["equivalence"] for r in rows)
    return {"recall": pr(n, len(rows)), "missing": [r["term"] for r in rows if not r["equivalence"]]}


def _facets(g, dtype):
    out = []
    for lst in g.objects(dtype, OWL.withRestrictions):
        for f in Collection(g, lst):
            for p, o in g.predicate_objects(f):
                if str(p).startswith(str(XSD)) and isinstance(o, Literal):
                    try:
                        out.append((short(p), float(o)))
                    except ValueError:
                        pass
    return out


def _reachable_datatypes(g):
    """Datatype nodes reachable from a class axiom (subClassOf or
    equivalentClass), so an orphaned datatype node does not count."""
    found, seen = [], set()

    def walk(n, depth=0):
        if depth > 8 or not isinstance(n, BNode) or n in seen:
            return
        seen.add(n)
        if (n, OWL.onDatatype, None) in g:
            found.append(n)
        for p in (OWL.someValuesFrom, OWL.allValuesFrom, OWL.complementOf):
            walk(g.value(n, p), depth + 1)
        for p in (OWL.intersectionOf, OWL.unionOf):
            for lst in g.objects(n, p):
                for m in Collection(g, lst):
                    walk(m, depth + 1)
    for c in g.subjects(RDF.type, OWL.Class):
        for b in list(g.objects(c, RDFS.subClassOf)) + list(g.objects(c, OWL.equivalentClass)):
            walk(b)
    return found


def numeric(run: Run, gold) -> dict:
    g = run.g
    encoded = []          # (facet, value) from datatype restrictions in class axioms
    for dt in _reachable_datatypes(g):
        encoded += _facets(g, dt)
    for c in g.subjects(RDF.type, OWL.Class):
        for b in g.objects(c, RDFS.subClassOf):
            v = g.value(b, OWL.hasValue) if isinstance(b, BNode) else None
            if isinstance(v, Literal):
                try:
                    encoded.append(("hasValue", float(v)))
                except ValueError:
                    pass
    textual = " ".join(str(o) for o in g.objects(None, IAO_DEF)) + " " + \
        " ".join(str(o) for o in g.objects(None, RDFS.comment))
    rows, v_ok, f_ok, t_only = [], 0, 0, 0
    for n in gold["numeric_limits"]:
        val = float(n["value"])
        hits = [f for f, v in encoded if abs(v - val) < 1e-9]
        want_facet = FACET.get(n["comparator"])
        exact = bool(hits) and ((want_facet in hits or DUAL[want_facet] in hits) if want_facet else True)
        in_text = bool(re.search(rf"(?<![\d.]){re.escape(str(n['value'])).replace(',', '')}(?![\d])",
                                 textual.replace(",", "")))
        rows.append({**n, "encoded": bool(hits), "facet_ok": exact, "text_only": in_text and not hits})
        v_ok += bool(hits)
        f_ok += exact
        t_only += in_text and not hits
    return {"value_recall": pr(v_ok, len(rows)), "facet_accuracy": pr(f_ok, len(rows)),
            "text_only": t_only, "missing": [f"{r['section']} {r['quality']} {r['value']} {r['unit']}"
                                             for r in rows if not r["encoded"]], "rows": rows}


def positions(run: Run, gold) -> dict:
    rows = []
    for p in gold["positions"]:
        e = run.find(p["label"], OWL.Class)
        if e is None:       # fall back: a position of the right kind grounded in the right section
            want = p.get("key") or unit_key(p["grounded_in"])
            for c in run.ents:
                if LOF_KIND[p["kind"]] in run.ancestors(c) and cites(run.citations(c), want):
                    e = c
                    break
        row = {"label": p["label"], "found": e is not None}
        if e is not None:
            anc = run.ancestors(e)
            row["kind_ok"] = LOF_KIND[p["kind"]] in anc
            row["grounding_ok"] = cites(run.citations(e), p.get("key") or unit_key(p["grounded_in"]))
            holders = []
            for prop, _, f in run.restrictions(e):
                if str(prop) == HELD_BY:
                    inner = run.g.value(f, OWL.someValuesFrom) if isinstance(f, BNode) else None
                    holders.append(run.label(inner) if isinstance(inner, URIRef) else run.label(f))
            role = run.find(p["holder_role"]) if p.get("holder_role") else None
            row["holder_ok"] = bool(role is not None and any(norm(h) in {norm(run.label(role)),
                                    norm(run.label(role)).replace(" role", "")} for h in holders))
            row["matched"] = run.label(e)
        rows.append(row)
    f = [r for r in rows if r["found"]]
    return {"recall": pr(len(f), len(rows)),
            "kind_accuracy": pr(sum(r["kind_ok"] for r in f), len(f)),
            "holder_accuracy": pr(sum(r["holder_ok"] for r in f), len(f)),
            "grounding_accuracy": pr(sum(r["grounding_ok"] for r in f), len(f)),
            "fully_correct": pr(sum(r["kind_ok"] and r["holder_ok"] and r["grounding_ok"] for r in f), len(rows)),
            "missing": [r["label"] for r in rows if not r["found"]], "rows": rows}


def roles_acts(run: Run, gold) -> dict:
    def score(items, lof_ids):
        rows = []
        for t in items:
            e = run.find(t, OWL.Class)
            rows.append({"term": t, "found": e is not None,
                         "under_lof": e is not None and bool(lof_ids & run.ancestors(e))})
        return {"recall": pr(sum(r["found"] for r in rows), len(rows)),
                "under_lof": pr(sum(r["under_lof"] for r in rows), len(rows)),
                "missing": [r["term"] for r in rows if not r["found"]]}
    return {"roles": score(gold["roles"], LOF_ROLES), "acts": score(gold["acts"], LOF_ACTS)}


def split_sections(text: str, heading_rx: str | None = None) -> dict[str, str]:
    rx = re.compile(heading_rx, re.M) if heading_rx else HEADING_RX
    marks = [(m.start(), m.group(1).rstrip(".")) for m in rx.finditer(text)]
    out = {}
    for i, (pos, key) in enumerate(marks):
        end = marks[i + 1][0] if i + 1 < len(marks) else len(text)
        out[key] = out.get(key, "") + text[pos:end]
    return out


def attribution(run: Run, gold, source_text: str | None) -> dict:
    """Does the section a class cites contain the class's term?"""
    if not source_text:
        return {"skipped": "no --source"}
    secs = split_sections(source_text, gold.get("heading_regex"))
    if not secs:
        return {"error": "source has no unit headings (§, Section, Article, Chapter, Rule, or the "
                         "gold's heading_regex); ingest it with headings kept"}
    checked, bad = 0, []
    for e in run.ents:
        if (e, RDF.type, OWL.Class) not in run.g:
            continue
        cited = [k for k in secs if cites(run.citations(e), k)]
        if not cited:
            continue
        lab = norm(run.label(e))
        lab = re.sub(r"\b(role|act|duty to|duty not to|power to|operation|event)\b", " ", lab).strip()
        words = [w for w in lab.split() if len(w) > 3]
        if not words:
            continue
        checked += 1
        body = norm(" ".join(secs[s] for s in cited))
        if not any(w in body for w in words):
            bad.append({"class": run.label(e), "cites": cited})
    return {"checked": checked, "accuracy": pr(checked - len(bad), checked), "failures": bad[:40]}


def cross_refs(run: Run, gold) -> dict:
    rows = []
    blob = " ".join(" ".join(str(o) for o in run.g.objects(e, None)) for e in run.ents)
    for x in gold["cross_references"]:
        if x["status"] == "in force":
            continue
        cited = re.escape(x["cites"].split()[-1])
        flagged = bool(re.search(cited + r".{0,200}(repeal|reserved|not in force|dangling|unresolved)", blob, re.I | re.S)
                       or re.search(r"(repeal|reserved|not in force|dangling|unresolved).{0,200}" + cited, blob, re.I | re.S))
        rows.append({"from": x["from"], "cites": x["cites"], "flagged": flagged})
    return {"flagged": pr(sum(r["flagged"] for r in rows), len(rows)), "rows": rows}


def contradictions(run: Run, gold) -> dict:
    rows = []
    for c in gold["contradictions"]:
        senses = [e for e in run.ents if norm(c["term"]) in norm(run.label(e))
                  and (e, IAO_DEF, None) in run.g]
        sources = set()
        for e in senses:
            for b in c.get("between", []):
                if cites(run.citations(e), unit_key(b)):
                    sources.add(b)
        typed = any(norm(c["term"]) in norm(run.label(e)) and
                    any("K_B2" in a or "Equivocation" in a for a in run.ancestors(e)) for e in run.ents)
        rows.append({"id": c["id"], "scoped_senses": len(senses), "sources_cited": sorted(sources),
                     "surfaced": typed or (len(senses) >= 2 and len(sources) >= 2)})
    return {"surfaced": pr(sum(r["surfaced"] for r in rows), len(rows)), "rows": rows}


# ---------------------------------------------------------------- reasoner tests
def competency(run: Run, gold, extra_files: list[str]) -> dict:
    try:
        import owlready2 as o
    except Exception as e:  # pragma: no cover
        return {"error": f"owlready2 unavailable: {e}"}
    g0 = run.g
    results = []
    # the data property that carries a measured value: the one used inside a
    # datatype restriction in the definition of the expected class
    def value_prop(cls):
        bodies = [b for b in g0.objects(cls, OWL.equivalentClass)] + \
                 [b for b in g0.objects(cls, RDFS.subClassOf) if isinstance(b, BNode)]
        for b in bodies:
            r = value_prop_inner(b)
            if r is not None:
                return r
        return None

    def value_prop_inner(node, depth=0):
        if depth > 4:
            return None
        p = g0.value(node, OWL.onProperty)
        f = g0.value(node, OWL.someValuesFrom)
        if p is not None and isinstance(f, BNode) and (f, OWL.onDatatype, None) in g0:
            return p
        for lst in g0.objects(node, OWL.intersectionOf):
            for m in Collection(g0, lst):
                if isinstance(m, BNode):
                    r = value_prop_inner(m, depth + 1)
                    if r is not None:
                        return r
        if isinstance(f, BNode):
            return value_prop_inner(f, depth + 1)
        return None

    def reason(abox: rdflib.Graph):
        g = rdflib.Graph()
        for t in g0:
            g.add(t)
        for t in list(g.triples((None, OWL.imports, None))):
            g.remove(t)
        for f in extra_files:
            g.parse(f)
        for t in list(g.triples((None, OWL.imports, None))):
            g.remove(t)
        g += abox
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "cq.owl"
            g.serialize(str(path), format="xml")
            world = o.World()
            onto = world.get_ontology(path.as_uri()).load()
            try:
                with onto:
                    o.sync_reasoner_hermit(world, infer_property_values=False, debug=0)
            except o.OwlReadyInconsistentOntologyError:
                return world, False
            return world, True

    T = "http://bfo-agent.local/cq/"
    for cq in gold["competency"]:
        ind = URIRef(T + cq["id"])
        ab = rdflib.Graph()
        spec = cq["individual"]
        missing = []
        types = spec.get("types") or [spec["type"]]
        for t in types:
            c = run.find(t, OWL.Class)
            if c is None:
                missing.append(t)
            else:
                ab.add((ind, RDF.type, c))
        ab.add((ind, RDF.type, OWL.NamedIndividual))
        if "quality" in spec:
            q = spec["quality"]
            qc = run.find(q["type"], OWL.Class)
            target = run.find(list(cq["expect"])[0], OWL.Class)
            vp = value_prop(target) if target is not None else None
            if qc is None or vp is None:
                missing.append(f"{q['type']} with a value property" if qc is None else
                               "a datatype restriction defining " + list(cq["expect"])[0])
            else:
                qi = URIRef(T + cq["id"] + "_q")
                ab.add((qi, RDF.type, qc))
                ab.add((qi, RDF.type, OWL.NamedIndividual))
                bearer = next(iter(BEARER_OF & {str(p) for p in g0.predicates()}), OBO + "BFO_0000196")
                ab.add((ind, URIRef(bearer), qi))
                ab.add((qi, vp, Literal(str(q["value"]), datatype=XSD.decimal)))
        if "relation" in spec:
            rel = spec["relation"]
            rp = run.find(rel["label"])
            fc = run.find(rel["filler_type"], OWL.Class)
            if rp is None or fc is None:
                missing.append(rel["label"] if rp is None else rel["filler_type"])
            else:
                fi = URIRef(T + cq["id"] + "_f")
                ab.add((fi, RDF.type, fc))
                ab.add((fi, RDF.type, OWL.NamedIndividual))
                ab.add((ind, rp, fi))
        if missing:
            results.append({"id": cq["id"], "question": cq["question"], "pass": False,
                            "runnable": False, "missing": missing})
            continue
        if "_inconsistent" in cq["expect"]:
            _, consistent = reason(ab)
            results.append({"id": cq["id"], "question": cq["question"], "runnable": True,
                            "pass": (not consistent) == cq["expect"]["_inconsistent"]})
            continue
        world, consistent = reason(ab)
        if not consistent:
            results.append({"id": cq["id"], "question": cq["question"], "runnable": True,
                            "pass": False, "note": "ontology inconsistent with the test individual"})
            continue
        indiv = world.search_one(iri=str(ind))
        got = {str(c.iri) for c in indiv.INDIRECT_is_a if hasattr(c, "iri")}
        ok = True
        for lab_, want in cq["expect"].items():
            c = run.find(lab_, OWL.Class)
            ok &= ((str(c) in got) == want) if c is not None else (not want)
        results.append({"id": cq["id"], "question": cq["question"], "runnable": True, "pass": ok})
    return {"pass_rate": pr(sum(r["pass"] for r in results), len(results)), "rows": results}


# ---------------------------------------------------------------- driver
WEIGHTS = {"units.recall": 1, "definitions.source_accuracy": 2, "equivalence.recall": 1,
           "numeric.facet_accuracy": 2, "positions.fully_correct": 2, "roles_acts.roles.under_lof": 1,
           "roles_acts.acts.under_lof": 1, "attribution.accuracy": 1, "cross_refs.flagged": 1,
           "competency.pass_rate": 2}


def get(card, dotted):
    cur = card
    for k in dotted.split("."):
        if not isinstance(cur, dict) or k not in cur:
            return None
        cur = cur[k]
    return cur


def score(path, gold_path, source=None, extra=(), use_reasoner=False) -> dict:
    gold = json.loads(Path(gold_path).read_text(encoding="utf-8"))
    g = rdflib.Graph()
    g.parse(path)
    run = Run(g, gold.get("aliases", {}))
    src = Path(source).read_text(encoding="utf-8", errors="replace") if source else None
    card = {"file": str(path), "gold": str(gold_path)}
    if gold.get("units") or gold.get("provisions"):
        card["units"] = units(run, gold)
    if gold.get("definitions"):
        card["definitions"] = definitions(run, gold)
    if gold.get("equivalences"):
        card["equivalence"] = equivalence(run, gold)
    if gold.get("numeric_limits") or gold.get("quantities"):
        gold.setdefault("numeric_limits", gold.get("quantities"))
        card["numeric"] = numeric(run, gold)
    if gold.get("positions"):
        card["positions"] = positions(run, gold)
    if gold.get("roles") or gold.get("acts"):
        gold.setdefault("roles", []); gold.setdefault("acts", [])
        card["roles_acts"] = roles_acts(run, gold)
    if gold.get("units") or gold.get("provisions"):
        card["attribution"] = attribution(run, gold, src)
    if gold.get("cross_references"):
        card["cross_refs"] = cross_refs(run, gold)
    if gold.get("contradictions"):
        card["contradictions"] = contradictions(run, gold)
    if use_reasoner and gold.get("competency"):
        card["competency"] = competency(run, gold, list(extra))
    vals = [(get(card, k), w) for k, w in WEIGHTS.items()]
    vals = [(v, w) for v, w in vals if isinstance(v, (int, float))]
    card["precision_index"] = round(sum(v * w for v, w in vals) / sum(w for _, w in vals), 4) if vals else None
    card["index_components"] = {k: get(card, k) for k in WEIGHTS}
    return card


def summary(card) -> str:
    L = [f"precision: {card['file']}",
         f"  index                     {card['precision_index']}"]
    for k in WEIGHTS:
        if card["index_components"][k] is not None:
            L.append(f"  {k:<28}{card['index_components'][k]}")
    if "numeric" in card:
        L.append(f"  numeric.value_recall        {card['numeric']['value_recall']}  (text only: {card['numeric']['text_only']})")
        if card["numeric"]["missing"]:
            L.append("  bounds not encoded: " + "; ".join(card["numeric"]["missing"][:6]) +
                     (" ..." if len(card["numeric"]["missing"]) > 6 else ""))
    if "definitions" in card:
        L.append(f"  definitions.misattributed   {len(card['definitions']['misattributed'])}")
    if "contradictions" in card:
        L.append(f"  contradictions.surfaced     {card['contradictions']['surfaced']}")
    if card.get("positions", {}).get("missing"):
        L.append("  positions missing: " + "; ".join(card["positions"]["missing"][:6]))
    for r in card.get("competency", {}).get("rows", []):
        L.append(f"  {r['id']} {'PASS' if r['pass'] else 'FAIL'}  {r['question']}"
                 + ("" if r.get("runnable", True) else f"  (not runnable: missing {', '.join(r['missing'])})"))
    return "\n".join(L)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("run")
    ap.add_argument("--gold", required=True)
    ap.add_argument("--source")
    ap.add_argument("--with", dest="extra", nargs="*", default=[],
                    help="ontology files merged for the reasoner (LOF kernels, BFO)")
    ap.add_argument("--reasoner", action="store_true")
    ap.add_argument("--json")
    ap.add_argument("--fail-on", action="append", default=[],
                    help='e.g. "numeric.facet_accuracy<0.9"; repeatable')
    a = ap.parse_args(argv)
    card = score(a.run, a.gold, a.source, a.extra, a.reasoner)
    print(summary(card))
    if a.json:
        Path(a.json).write_text(json.dumps(card, indent=1, ensure_ascii=False), encoding="utf-8")
    failed = []
    for cond in a.fail_on:
        m = re.match(r"^([\w.]+)\s*(<=|>=|<|>)\s*([\d.]+)$", cond)
        if not m:
            raise SystemExit(f"bad --fail-on: {cond}")
        v = get(card, m.group(1))
        if v is None:
            failed.append(f"{m.group(1)} unavailable")
            continue
        t = float(m.group(3))
        if {"<": v < t, ">": v > t, "<=": v <= t, ">=": v >= t}[m.group(2)]:
            failed.append(f"{cond} (value {v})")
    if failed:
        print("FAIL: " + "; ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
