"""Agent nouns are roles, not bearers (proposer rule 23, lint PC-24).

A party the text names by what it is designated, appointed, authorized or
acting as -- "visual observer means a person who is designated ...", "remote
pilot in command", owner, operator, applicant, holder -- is a ROLE (BFO_0000023)
that inheres in (BFO_0000197) some human being or organization. Typing it as a
material entity (a kind of person) makes every duty "held by" it clash with
the LOF position pattern, whose holder is a role: the cause of the 14 CFR 107
"inconsistent" proposals for visual observer, owner and operator. Any genre:
"referee", "trustee", "principal investigator", "guardian" are the same case.

* :func:`check` -- PC-24 violations for a proposal (gated by
  ``config.QS_REQUIRE_ROLE_DISCIPLINE``).
* :func:`conflation` -- does a reasoner/lint rejection come from such a
  conflation? (used by the gate to name the reason).
* :func:`role_rewrite` -- the repair: retype the class as a role that inheres
  in its former bearer kind, and give the duties a holder that bears it.

Who holds a duty: LOF declares ``held by`` (ODP003_0001100) with range
material entity, and BFO makes role and material entity disjoint, so a duty
"held by some VisualObserver" with VisualObserver a role is unsatisfiable.
The consistent pattern (legal_positions P-2) is: the duty is held by the
role's BEARER -- "visual observer holder", a material entity that bears
(BFO_0000196) the visual observer role. The rewrite builds exactly that.
"""
from __future__ import annotations

import re

ROLE = "BFO_0000023"
INHERES_IN = "BFO_0000197"
HELD_BY = "ODP003_0001100"
BEARER_OF = "BFO_0000196"
_BEARS = {"BFO_0000196", "RO_0000053", "RO_0000087"}   # bearer of / has role
MATERIAL_ENTITY = "BFO_0000040"
INDEPENDENT_CONTINUANT = "BFO_0000004"
# BFO 2020 independent continuants (BFO_0000004 and its subclasses).
_IC = {"BFO_0000004", "BFO_0000040", "BFO_0000030", "BFO_0000027", "BFO_0000024",
       "BFO_0000141", "BFO_0000029", "BFO_0000006", "BFO_0000018", "BFO_0000026",
       "BFO_0000009", "BFO_0000028", "BFO_0000140", "BFO_0000146", "BFO_0000147",
       "BFO_0000142"}

# Head nouns that name a party by function or designation.
_AGENT_HEAD = re.compile(
    r"\b(?:owner|operator|observer|applicant|pilot|holder|licen[cs]ee|registrant|"
    r"certificate holder|controller|processor|trustee|guardian|agent|representative|"
    r"officer|inspector|examiner|investigator|sponsor|licensor|assignee|beneficiary|"
    r"custodian|administrator|executor|referee|delegate|proxy|nominee|designee|"
    r"crewmember|crew member|instructor|supervisor|manager|commander)s?\b", re.I)
# Designation wording in a defining span.
_DESIGNATION = re.compile(
    r"\b(?:designated|appointed|authori[sz]ed|acting as|in command|holder of|holds|"
    r"responsible for|charged with|elected|nominated|employed as|serving as)\b", re.I)
_DEFINES = re.compile(r"^\W*(?:the term\s+)?[\"'“‘]?(?P<term>[^\"'”’]{2,80}?)[\"'”’]?\s*"
                      r"(?:,[^,]{0,60},\s*)?(?:means|shall mean|is defined as|refers to|denotes)\b",
                      re.I)
# Kinds that are genuinely material even though the head word matches
# ("pilot station", "control station", "operator interface").
_MATERIAL_HEAD = re.compile(r"\b(?:station|equipment|device|aircraft|vehicle|system|interface|"
                            r"console|light|seat|license|licence|certificate|record)s?\s*$", re.I)


def _frag(ref: str | None) -> str:
    ref = (ref or "").strip()
    for sep in ("#", "/", ":"):
        ref = ref.rsplit(sep, 1)[-1]
    return ref


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", re.sub(r"([a-z])([A-Z])", r"\1 \2", s or "").lower()).strip()


def is_agent_noun(label: str) -> bool:
    lab = (label or "").strip()
    return bool(lab) and bool(_AGENT_HEAD.search(lab)) and not _MATERIAL_HEAD.search(lab)


def _ancestors_ic(ent, proposal, manager) -> bool:
    """Is ``ent`` (a proposed class) under an independent continuant, directly
    (its bfo_type / parent) or through the catalog (the parent's ancestors in
    the working ontology)?"""
    if _frag(ent.bfo_type) in _IC:
        if _frag(ent.bfo_type) != INDEPENDENT_CONTINUANT or not ent.parent_class:
            return True
    parent = _frag(ent.parent_class)
    if not parent:
        return _frag(ent.bfo_type) in _IC
    if parent in _IC:
        return True
    # parent proposed in the same proposal
    for other in proposal.entities:
        if other is not ent and parent in (_frag(other.iri_suggestion), _frag(other.existing_iri)):
            return _frag(other.bfo_type) in _IC
    if manager is not None:
        try:
            for c in manager.working.classes():
                if c.name == parent:
                    return any(getattr(a, "name", "") in _IC for a in c.ancestors())
        except Exception:
            pass
    return _frag(ent.bfo_type) in _IC


def _held_by_objects(proposal) -> set[str]:
    return {_frag(r.o) for r in getattr(proposal, "relations", []) or []
            if _frag(r.p) == HELD_BY}


def _designated_in_span(ent) -> bool:
    span = getattr(ent, "source_span", None) or ""
    m = _DEFINES.search(span)
    if not m or _norm(m.group("term")) not in (_norm(ent.label), _norm(_frag(ent.iri_suggestion))):
        return False
    return bool(_DESIGNATION.search(span[m.end():]))


def _role_under_bearer(proposal, manager=None) -> list:
    """Role-typed classes placed under an independent-continuant parent
    (role and bearer kind are disjoint in BFO)."""
    out = []
    for e in proposal.entities:
        if e.kind != "class" or _frag(e.bfo_type) != ROLE or not e.parent_class \
                or _frag(e.parent_class) == ROLE:
            continue
        probe = e.model_copy(update={"bfo_type": "BFO_0000002"})
        if _ancestors_ic(probe, proposal, manager):
            out.append(e)
    return out


def _role_refs(proposal, manager=None) -> set[str]:
    refs = {_frag(e.iri_suggestion) for e in proposal.entities if _frag(e.bfo_type) == ROLE}
    refs |= {_frag(e.existing_iri) for e in proposal.entities
             if _frag(e.bfo_type) == ROLE and e.existing_iri}
    return refs - {""}


def bears_a_role(ent, proposal, manager=None) -> bool:
    """``ent`` is a role's bearer kind (the P-2 holder): the proposal or the
    ontology says it bears / has some role."""
    me = {_frag(ent.iri_suggestion), _frag(ent.existing_iri)} - {""}
    roles = _role_refs(proposal, manager)
    for r in getattr(proposal, "relations", []) or []:
        if _frag(r.s) in me and _frag(r.p) in _BEARS:
            obj = re.sub(r"^\s*(?:some|only)\s+", "", r.o or "")
            if _frag(obj) in roles or _frag(obj) == ROLE or manager is None:
                return True
            if _is_role_in_ontology(_frag(obj), manager):
                return True
    if manager is not None:
        try:
            for c in manager.working.classes():
                if c.name in me:
                    for x in c.is_a:
                        prop = getattr(getattr(x, "property", None), "name", "")
                        if prop in _BEARS:
                            return True
        except Exception:
            pass
    return False


def _is_role_in_ontology(name: str, manager) -> bool:
    try:
        for c in manager.working.classes():
            if c.name == name:
                return any(getattr(a, "name", "") == ROLE for a in c.ancestors())
    except Exception:
        pass
    return False


def offenders(proposal, manager=None) -> list:
    """Class entities typed as independent continuants that the text names
    as roles (agent-noun label, designation in their defining span), unless
    they are the bearer kind of a role (the P-2 holder)."""
    out = []
    for e in proposal.entities:
        if e.kind != "class" or _frag(e.bfo_type) == ROLE:
            continue
        named_as_role = is_agent_noun(e.label) or _designated_in_span(e)
        if named_as_role and _ancestors_ic(e, proposal, manager) \
                and not bears_a_role(e, proposal, manager):
            out.append(e)
    return out


def roles_holding(proposal, manager=None) -> list:
    """Role-typed classes put directly in the ``held by`` slot of a position
    (held-by's range is material entity: unsatisfiable)."""
    held = _held_by_objects(proposal)
    return [e for e in proposal.entities
            if e.kind == "class" and _frag(e.bfo_type) == ROLE
            and ({_frag(e.iri_suggestion), _frag(e.existing_iri)} & held)]


def check(proposal, manager=None) -> list:
    """PC-24 violations."""
    from .construction_linter import Violation
    return [Violation(
        rule="PC-24", offending_term=e.label,
        suggested_rewrite=(f"'{e.label}' names a party by what it is designated or acts as: make it "
                           f"a role (bfo_type BFO_0000023) that inheres in (BFO_0000197) some human "
                           f"being or organization, not a subclass of person or material entity; "
                           f"duties, claims and powers are held by (ODP003_0001100) the role"),
        detail="role/bearer conflation: an agent noun typed as an independent continuant")
        for e in offenders(proposal, manager)]


def conflation(proposal, result=None, manager=None) -> list[str]:
    """Labels of the terms whose role/bearer conflation explains a gate
    rejection: an offending entity among the unsatisfiable classes, or (when
    the reasoner gives no class, an outright inconsistency) any offender, or a
    lint clash between the role category and an independent continuant."""
    offs = offenders(proposal, manager)
    # also: a role-typed class placed under an independent-continuant parent
    offs += _role_under_bearer(proposal, manager)
    offs += [e for e in roles_holding(proposal, manager) if e not in offs]
    if not offs:
        return []
    if result is None:
        return [e.label for e in offs]
    unsat = {_frag(u) for u in (getattr(result, "unsat_classes", None) or [])}
    pair = {_frag(x) for x in (getattr(result, "clash_pair", None) or ())}
    subject = _frag(getattr(result, "subject", None))
    hit = [e for e in offs if {_frag(e.iri_suggestion), _frag(e.existing_iri)} & (unsat | {subject})]
    if hit:
        return [e.label for e in hit]
    if ROLE in pair and pair & _IC:
        return [e.label for e in offs]
    if not unsat:
        return [e.label for e in offs]
    return []


def _holder_iri(role_iri: str) -> str:
    pre, _, local = (role_iri or "").rpartition(":") if "://" not in (role_iri or "") \
        else (role_iri.rsplit("#", 1)[0] + "#", "", role_iri.rsplit("#", 1)[-1])
    return f"{pre}{':' if pre and not pre.endswith(('#', ':')) else ''}{local}Holder"


def role_rewrite(proposal, manager=None):
    """A copy of ``proposal`` with the role/bearer conflation undone (rule 23
    with P-2): each offender becomes a ROLE inhering in its former bearer
    kind; a holder class (material entity, under that kind) bears the role;
    every position ``held by`` the role is held by the holder instead.
    Returns (new_proposal, notes) or (None, []) when nothing to do."""
    from .schema import Entity, Relation
    offs = offenders(proposal, manager)
    labels = {e.label for e in offs}
    labels |= {e.label for e in _role_under_bearer(proposal, manager)}
    labels |= {e.label for e in roles_holding(proposal, manager)}
    if not labels:
        return None, []
    new = proposal.model_copy(deep=True)
    held = _held_by_objects(new)
    notes = []
    for e in list(new.entities):
        if e.label not in labels or e.kind != "class":
            continue
        subj = e.iri_suggestion
        bearer = e.parent_class if e.parent_class and _frag(e.parent_class) not in (ROLE, "") else None
        if not bearer or _frag(bearer) in (INDEPENDENT_CONTINUANT, "BFO_0000002", "BFO_0000001"):
            bearer = MATERIAL_ENTITY
        if _frag(e.bfo_type) != ROLE:
            e.bfo_type, e.bfo_label = ROLE, "role"
        e.parent_class = None
        new.relations = [r for r in new.relations
                         if not (r.s in (subj, e.existing_iri) and "subclassof" in (r.p or "").lower()
                                 and _frag(r.o) in (_IC | {_frag(bearer)}))]
        if not any(r.s == subj and _frag(r.p) == INHERES_IN for r in new.relations):
            new.relations.append(Relation(
                s=subj, p=INHERES_IN, o=bearer, quantifier="some",
                rationale="rule 23: an agent noun names a role; it inheres in its bearer kind"))
        e.rationale = ((e.rationale or "") + f" [role rewrite: '{e.label}' is a role inhering in "
                       f"{_frag(bearer)}, not a kind of it]").strip()
        note = f"role/bearer conflation: '{e.label}' rewritten as a role inhering in {_frag(bearer)}"
        if {_frag(subj), _frag(e.existing_iri)} & held:
            # positions held by the role are held by its bearer (P-2)
            hiri = _holder_iri(subj)
            if not any(x.iri_suggestion == hiri for x in new.entities):
                new.entities.append(Entity(
                    label=f"{e.label} holder", iri_suggestion=hiri,
                    bfo_type=_frag(bearer) if _frag(bearer) in _IC else MATERIAL_ENTITY,
                    bfo_label="material entity", kind="class",
                    parent_class=bearer if _frag(bearer) not in _IC else None,
                    rationale=f"P-2: the bearer of the {e.label} role, which holds its positions",
                    definition=f"A {('human being or organization' if _frag(bearer) in _IC else _frag(bearer))} "
                               f"that bears the {e.label} role."))
                new.relations.append(Relation(
                    s=hiri, p=BEARER_OF, o=subj, quantifier="some",
                    rationale="P-2: the holder bears the role"))
            for r in new.relations:
                if _frag(r.p) == HELD_BY and _frag(r.o) in (_frag(subj), _frag(e.existing_iri)):
                    r.o = hiri
            note += f"; its positions are held by '{e.label} holder'"
        notes.append(note)
    return new, notes
