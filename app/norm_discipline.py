"""Norm-encoding discipline: lint checks and proposal repairs that keep
regulatory text from being written as false necessary conditions.

* PC-27  definition coverage: a class is written with owl:equivalentClass
         only when every differentia phrase in its definiens is encoded by
         the proposal (parents, restrictions, bounds). Otherwise the class
         keeps subClassOf and is annotated ``definitionStatus "partial"``.
* PC-28  deontic limits (rule 26): "must be no less than", "may not exceed",
         "cannot be higher than" bound conduct. They yield a violation class
         and a duty, never a subClassOf bound on the bearer class.
* PC-29  distributive subjects: one legal-position class per party; a class
         never carries two held-by restrictions (held by is functional).
* PC-30  official-act prohibitions ("No X will be issued", "may not
         authorize") are disabilities / limits on a power, not complementOf.
* PC-31  "X means an A and its ...": a system is not a subclass of its main
         component A.

Pure functions over the Proposal; :mod:`app.ontology_manager` calls
:func:`repair_proposal` before writing and :func:`definition_coverage` when
deciding whether to write an equivalence.
"""
from __future__ import annotations

import re
from typing import Optional

LOF_NS = "https://w3id.org/lof/"
HELD_BY = "ODP003_0001100"
DIRECTED_AT = "ODP004_0001103"
HAS_REALIZATION = "BFO_0000054"
DUTY = "ODP003_0001002"
DISABILITY = "ODP003_0001008"
POWER = "ODP003_0001005"

# ------------------------------------------------------------------ words
_STOP = frozenset("""
a an the of or and nor by to for from in on at with within into onto upon
that which who whom whose where when is are was were be been being has have
had any each every all some such its it their his her this these those
as than then so if not no but only also other another same either neither
including includes include means mean meaning defined define definition
used use using person persons entity entities thing things one ones
less more greater fewer higher lower least most no
""".split())

_DEONTIC = re.compile(
    r"\b(must|shall|may\s+not|cannot|can\s*not|must\s+not|shall\s+not|"
    r"will\s+not|is\s+prohibited|are\s+prohibited|(?:is|are)\s+not\s+permitted|"
    r"is\s+required|are\s+required)\b", re.I)

_OFFICIAL_ACT_BAR = re.compile(
    r"\bno\s+(?:\w+\s+){0,4}(?:will|shall|may)\s+be\s+"
    r"(?:issued|granted|authorized|authorised|approved|waived|renewed|certified)\b"
    r"|\b(?:may|shall|will)\s+not\s+(?:\w+\s+)?"
    r"(?:authorize|authorise|issue|grant|approve|waive|renew|certify)\b"
    r"|\bis\s+not\s+authorized\s+to\b", re.I)

_SYSTEM_DEFINIENS = re.compile(
    r"\b(?:means|is)\s+(?:an?|the)\s+(?P<head>[\w\- ]+?)\s+and\s+its\b", re.I)

_DEFINIENS_START = re.compile(r"\b(?:means|is\s+defined\s+as|refers\s+to)\b", re.I)


def _g(o, name):
    return getattr(o, name, None)


def _local(ref: str) -> str:
    return (ref or "").rstrip("/").split("#")[-1].split("/")[-1].split(":")[-1]


def _words(text: str) -> list[str]:
    """Lowercase word tokens; CamelCase and snake_case split."""
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text or "")
    return [w for w in re.split(r"[^A-Za-z0-9]+", text.lower()) if w]


def _stem(w: str) -> str:
    for suf in ("ations", "ation", "ings", "ing", "ions", "ion", "ers", "er",
                "ed", "es", "s", "ly"):
        if len(w) > len(suf) + 2 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def _match(a: str, b: str) -> bool:
    if a == b:
        return True
    sa, sb = _stem(a), _stem(b)
    if sa == sb:
        return True
    n = min(len(sa), len(sb))
    return n >= 5 and sa[:5] == sb[:5]


def definiens(span: str, label: str = "") -> str:
    """The defining part of a definitional span ("X means ..." -> "...")."""
    span = span or ""
    m = _DEFINIENS_START.search(span)
    if m:
        return span[m.end():]
    if label:
        i = span.lower().find(label.lower())
        if i >= 0:
            return span[i + len(label):]
    return span


def phrases(text: str) -> list[list[str]]:
    """Content-word runs of ``text``: noun/verb phrases split at function
    words and punctuation."""
    out, cur = [], []
    for tok in re.split(r"(\s+|[,;:().\"'])", text or ""):
        w = tok.strip().lower()
        if not w:
            continue
        ws = _words(w)
        if not ws or all(x in _STOP for x in ws) or re.fullmatch(r"[,;:().\"']", w):
            if cur:
                out.append(cur)
                cur = []
            continue
        cur.extend(x for x in ws if x not in _STOP)
    if cur:
        out.append(cur)
    return out


def _entity_by_ref(proposal, ref: str):
    loc = _local(ref)
    for e in (getattr(proposal, "entities", None) or []):
        if _g(e, "iri_suggestion") == ref or _local(_g(e, "iri_suggestion")) == loc:
            return e
    return None


def _ref_words(proposal, ref: str) -> list[str]:
    e = _entity_by_ref(proposal, ref)
    words = _words(_local(ref))
    if e is not None:
        words += _words(_g(e, "label"))
    return words


def encoded_vocabulary(ent, proposal, extra_labels: tuple[str, ...] = ()) -> list[str]:
    """Words the proposal encodes about ``ent``: parent labels, restriction
    property + filler labels, measured bounds."""
    vocab: list[str] = []
    if _g(ent, "parent_class"):
        vocab += _ref_words(proposal, _g(ent, "parent_class"))
    vocab += _words(getattr(ent, "bfo_label", "") or "")
    subj = {_g(ent, "iri_suggestion"), _local(_g(ent, "iri_suggestion"))}
    for r in (getattr(proposal, "relations", None) or []):
        if r.s not in subj and _local(r.s) not in subj:
            continue
        vocab += _words(_local(r.p))
        for ref in re.findall(r"[\w:]+", r.o or ""):
            vocab += _ref_words(proposal, ref)
    for qc in getattr(ent, "quantity_constraints", None) or []:
        vocab += _words(qc.quality) + _words(qc.unit) + [f"{qc.value:g}"]
        if qc.value_high is not None:
            vocab.append(f"{qc.value_high:g}")
        if qc.participant:
            vocab += _ref_words(proposal, qc.participant)
    for lab in extra_labels:
        vocab += _words(lab)
    return [v for v in vocab if v not in _STOP]


def definition_coverage(ent, proposal, extra_labels: tuple[str, ...] = ()) -> list[str]:
    """PC-27: the definiens phrases no part of the proposal encodes. Empty
    means every differentia is encoded (an equivalence is safe)."""
    span = _g(ent, "source_span") or _g(ent, "definition") or ""
    body = definiens(span, _g(ent, "label"))
    vocab = encoded_vocabulary(ent, proposal, extra_labels)
    missing = []
    for ph in phrases(body):
        content = [w for w in ph if not w.isdigit() or w not in vocab]
        if not content:
            continue
        if not any(_match(w, v) for w in content for v in vocab):
            missing.append(" ".join(ph))
    return missing


# --------------------------------------------------------------- deontic
def is_deontic(span: str) -> bool:
    return bool(_DEONTIC.search(span or ""))


def qc_is_deontic(qc, ent) -> bool:
    """A bound is a deontic limit when its own span (else the entity's)
    states it as a requirement or prohibition."""
    return getattr(qc, "constrains", "kind") == "conduct" or \
        is_deontic(getattr(qc, "source_span", None) or getattr(ent, "source_span", None) or "")


# ------------------------------------------------------------------ lint
def _viol(rule, term, rewrite, detail):
    from .construction_linter import Violation
    return Violation(rule=rule, offending_term=term, suggested_rewrite=rewrite, detail=detail)


def _finding(rule, term, detail):
    from .construction_linter import Finding
    return Finding(rule=rule, kernel_code="", locus="definition", term=term, detail=detail)


def check_definitions(proposal) -> list:
    """PC-27 findings: defined classes whose definiens is not fully encoded
    (written as subClassOf + definitionStatus "partial", not an equivalence)."""
    out = []
    for e in (getattr(proposal, "entities", None) or []):
        if _g(e, "kind") != "class" or not getattr(e, "defined", False):
            continue
        missing = definition_coverage(e, proposal)
        if missing:
            out.append(_finding("PC-27", _g(e, "label"),
                                "definiens not fully encoded, written as partial: "
                                + "; ".join(missing)))
    return out


def check_deontic_bounds(proposal) -> list:
    """PC-28 (rule 26): a deontic limit encoded as a kind bound."""
    out = []
    for e in (getattr(proposal, "entities", None) or []):
        for qc in getattr(e, "quantity_constraints", None) or []:
            span = getattr(qc, "source_span", None) or _g(e, "source_span") or ""
            if getattr(qc, "constrains", "kind") == "kind" and is_deontic(span):
                out.append(_viol(
                    "PC-28", _g(e, "label"),
                    f"'{qc.quality} {qc.comparator} {qc.value:g} {qc.unit}' is a deontic limit: "
                    f"set constrains='conduct' so it yields a violation class and a duty "
                    f"(rule 26), not a subClassOf bound on '{_g(e, "label")}'",
                    "deontic limit encoded as a necessary condition of the bearer class"))
    return out


def held_by_parties(proposal) -> dict[str, list]:
    """Subject -> held-by relations, for subjects with more than one party."""
    by: dict[str, list] = {}
    for r in (getattr(proposal, "relations", None) or []):
        if _local(r.p) == HELD_BY or (r.p or "").lower().replace("_", " ") in ("held by", "lof:held by"):
            by.setdefault(r.s, []).append(r)
    return {s: rs for s, rs in by.items() if len({_local(r.o) for r in rs}) > 1}


def check_distributive(proposal) -> list:
    """PC-29 findings: a class with two held-by restrictions (repaired on
    write by one position class per party)."""
    out = []
    for s, rs in held_by_parties(proposal).items():
        parties = ", ".join(sorted({_local(r.o) for r in rs}))
        out.append(_finding("PC-29", _local(s),
                            f"held by is functional; split into one position per party ({parties})"))
    return out


def _entity_span(proposal, ref) -> str:
    e = _entity_by_ref(proposal, ref)
    return (_g(e, "source_span") or "") if e is not None else ""


def official_act_complements(proposal) -> list:
    """Relations writing complementOf where the source bars an official act."""
    from . import owl_checks
    out = []
    span_all = getattr(proposal, "utterance", "") or ""
    for r in (getattr(proposal, "relations", None) or []):
        expr = owl_checks.parse_class_expression(r.o or "") if r.o else None
        if not expr or expr.get("op") not in ("not", "not_some"):
            continue
        span = " ".join([_entity_span(proposal, r.s), span_all])
        if _OFFICIAL_ACT_BAR.search(span):
            out.append(r)
    return out


def check_official_acts(proposal) -> list:
    """PC-30: a bar on an official act encoded as complementOf."""
    return [_viol("PC-30", _local(r.s),
                  f"'{r.s} {r.p} {r.o}': a bar on an official act is a disability "
                  f"(lof:{DISABILITY}) of the official, or a limit on the power "
                  f"(lof:{POWER}), not owl:complementOf",
                  "official-act prohibition encoded as a class complement")
            for r in official_act_complements(proposal)]


def system_component_head(ent) -> Optional[str]:
    """"X means an A and its ..." -> the words of A."""
    m = _SYSTEM_DEFINIENS.search(_g(ent, "source_span") or _g(ent, "definition") or "")
    return m.group("head").strip() if m else None


def _same_term(head: str, ref: str, proposal) -> bool:
    hw = [w for w in _words(head) if w not in _STOP]
    rw = [w for w in _ref_words(proposal, ref) if w not in _STOP]
    return bool(hw) and all(any(_match(h, r) for r in rw) for h in hw) and \
        len(set(_words(_local(ref)))) <= len(hw) + 1


def system_parent_refs(proposal) -> list[tuple]:
    """(entity, parent ref) pairs where a system is placed under its main
    component (from parent_class or a subClassOf relation)."""
    out = []
    for e in (getattr(proposal, "entities", None) or []):
        if _g(e, "kind") != "class":
            continue
        head = system_component_head(e)
        if not head:
            continue
        refs = [_g(e, "parent_class")] if _g(e, "parent_class") else []
        refs += [r.o for r in (getattr(proposal, "relations", None) or [])
                 if "subclassof" in (r.p or "").lower() and _local(r.s) == _local(_g(e, "iri_suggestion"))]
        for ref in refs:
            if ref and _same_term(head, ref, proposal):
                out.append((e, ref))
    return out


def check_system_component(proposal) -> list:
    """PC-31: "X means an A and its ..." must not make X a subclass of A."""
    return [_viol("PC-31", _g(e, "label"),
                  f"'{_g(e, "label")}' is a system that has '{_local(ref)}' as a part "
                  f"(BFO_0000178 has continuant part some {_local(ref)}); "
                  f"it is not a subclass of it",
                  "system placed under its main component")
            for e, ref in system_parent_refs(proposal)]


def check(proposal) -> tuple[list, list]:
    """(violations, findings) for the norm-encoding checks."""
    violations = check_deontic_bounds(proposal) + check_official_acts(proposal) \
        + check_system_component(proposal)
    findings = check_definitions(proposal) + check_distributive(proposal)
    return violations, findings


# --------------------------------------------------------------- repairs
def repair_proposal(proposal) -> tuple[object, list[str], list]:
    """Deterministic, verdict-safe rewrites applied before writing.

    Returns (proposal copy, warnings, official-act bars). The bars are the
    (subject ref, span) pairs the writer turns into disability classes."""
    if not hasattr(proposal, "model_copy"):
        return proposal, [], []
    p = proposal.model_copy(deep=True)
    warns: list[str] = []

    # PC-30: drop complementOf for barred official acts; writer mints a disability.
    bars = []
    for r in official_act_complements(p):
        p.relations.remove(r)
        bars.append((r.s, _entity_span(p, r.s) or p.utterance or ""))
        warns.append(f"'{r.s} {r.p} {r.o}': official-act bar written as a disability, not complementOf")

    # PC-29: one position class per party.
    from .schema import Entity, Relation
    for s, rs in held_by_parties(p).items():
        base = _entity_by_ref(p, s)
        for r in rs:
            p.relations.remove(r)
            party = _local(r.o)
            sub_ref = f"working:{_local(s)}{party[:1].upper()}{party[1:]}"
            if _entity_by_ref(p, sub_ref) is None:
                p.entities.append(Entity(
                    label=f"{base.label if base else _local(s)} of {_ref_label(p, r.o)}",
                    iri_suggestion=sub_ref,
                    bfo_type=base.bfo_type if base else "BFO_0000020",
                    bfo_label=base.bfo_label if base else "specifically dependent continuant",
                    kind="class", parent_class=s,
                    rationale=f"distributive subject: one position per party (PC-29)",
                    source_span=base.source_span if base else None,
                    source_locator=base.source_locator if base else None))
            p.relations.append(Relation(s=sub_ref, p=r.p, o=r.o, rationale=r.rationale,
                                        quantifier=r.quantifier))
        warns.append(f"'{_local(s)}': split into one position per party (held by is functional)")

    # PC-31: a system has its main component as a part; it is not a kind of it.
    for e, ref in system_parent_refs(p):
        if e.parent_class == ref:
            e.parent_class = None
        p.relations = [r for r in p.relations
                       if not ("subclassof" in (r.p or "").lower()
                               and _local(r.s) == _local(e.iri_suggestion) and r.o == ref)]
        p.relations.append(Relation(s=e.iri_suggestion, p="BFO_0000178", o=ref,
                                    rationale="system has its main component as a part (PC-31)",
                                    quantifier="some"))
        warns.append(f"'{e.label}': system is not a subclass of '{_local(ref)}'; has it as a part")
    return p, warns, bars


def _ref_label(proposal, ref) -> str:
    e = _entity_by_ref(proposal, ref)
    return e.label if e is not None else " ".join(_words(_local(ref)))


# ----------------------------------------------------------- owl helpers
def dedupe_and(members: list) -> list:
    """Members of an intersection with duplicates (by rendering) removed,
    order kept."""
    seen, out = set(), []
    for m in members:
        k = str(m)
        if k not in seen:
            seen.add(k)
            out.append(m)
    return out


def dedupe_intersections(onto) -> int:
    """Remove duplicate members of every owl:intersectionOf in ``onto``'s
    class axioms (recursively). Returns the number of members removed."""
    from owlready2 import And, Or, Not, Restriction
    removed = 0

    def walk(x):
        nonlocal removed
        if isinstance(x, And):
            uniq = dedupe_and(list(x.Classes))
            if len(uniq) != len(x.Classes):
                removed += len(x.Classes) - len(uniq)
                x.Classes = uniq
            for m in list(x.Classes):
                walk(m)
        elif isinstance(x, Or):
            for m in list(x.Classes):
                walk(m)
        elif isinstance(x, Not):
            walk(x.Class)
        elif isinstance(x, Restriction):
            walk(x.value)

    with onto:
        for c in list(onto.classes()):
            for e in list(c.is_a) + list(c.equivalent_to):
                walk(e)
    return removed
