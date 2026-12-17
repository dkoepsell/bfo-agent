"""Pydantic schemas for proposals, entities, relations, and API payloads."""
from __future__ import annotations
from datetime import datetime, timezone
from typing import Literal, Optional
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:12]}"


class QuantityConstraint(BaseModel):
    """A measured bound the source states on a class (app/quantities.py).

    Written as ``C SubClassOf bearer_of some (Q and hasValueIn<Unit> some
    decimal[facet value])`` (path 'bearer'), or through a participant
    (path 'participant': ``C SubClassOf has_participant some (P and
    bearer_of some (...))``), so the reasoner can test the bound. Any
    genre: a weight limit, a dose, a tolerance, an age, a deadline."""
    quality: str = Field(..., description="Label of the measured quality, e.g. 'takeoff weight'")
    quality_iri: Optional[str] = Field(None, description="IRI of an existing quality class to reuse")
    quality_bfo: str = Field("BFO_0000019", description="BFO class for a new quality class "
                             "(BFO_0000019 quality, BFO_0000016 disposition, BFO_0000038 temporal interval)")
    comparator: Literal["lt", "le", "gt", "ge", "eq", "range"]
    value: float
    value_high: Optional[float] = Field(None, description="Upper bound when comparator is 'range'")
    unit: str = Field(..., description="Unit, e.g. 'pound', 'knot', 'calendar day', 'mg/kg'")
    path: Literal["bearer", "participant"] = "bearer"
    # "conduct": the bound limits what may be done ("may not exceed 87
    # knots"), so a violation class is minted too (SPEC 4.6). "kind": the
    # bound is part of what makes something a kind ("less than 55 pounds").
    constrains: Literal["kind", "conduct"] = "kind"
    participant: Optional[str] = Field(None, description="For path 'participant': IRI of the participant class")
    source_span: Optional[str] = None

    @field_validator("comparator", mode="before")
    @classmethod
    def _norm_comparator(cls, v):
        alias = {"<": "lt", "<=": "le", "≤": "le", ">": "gt", ">=": "ge", "≥": "ge", "=": "eq",
                 "less_than": "lt", "at_most": "le", "more_than": "gt", "at_least": "ge", "between": "range"}
        v = (v or "").strip().lower() if isinstance(v, str) else v
        return alias.get(v, v)


class Entity(BaseModel):
    """A candidate entity proposed by the LLM.

    An entity is either a class (a universal like 'Mother') or an individual
    (a particular like 'Vanessa'). BFO typing applies to both: classes are
    subclasses of some BFO class; individuals are instances of some class.
    """
    label: str = Field(..., description="Human-readable name, e.g. 'Vanessa'")
    iri_suggestion: str = Field(
        ..., description="Suggested IRI with prefix, e.g. 'working:Vanessa'"
    )
    bfo_type: str = Field(
        ...,
        description="BFO class IRI fragment, e.g. 'BFO_0000040' for material entity",
    )
    bfo_label: str = Field(..., description="Human-readable BFO label")
    kind: Literal["individual", "class"] = "individual"
    parent_class: Optional[str] = Field(
        None,
        description="For class kind: IRI of parent class (defaults to bfo_type).",
    )
    rationale: str = Field(..., description="Why this BFO typing was chosen")
    is_new: bool = True
    existing_iri: Optional[str] = None
    recognition_locus: Optional[
        Literal["authority", "criteria", "assessor", "facts", "act",
                "effect", "remedy", "none"]
    ] = Field(
        None,
        description=(
            "Link of the recognition chain this term occupies, for ontologies "
            "with a declared institutional profile. 'none' means the term is "
            "not part of the chain. Absent for scientific-reference ontologies."
        ),
    )
    # QS-D1: genus-differentia definition (written as IAO_0000115) and the
    # source text it was drawn from (bfoagent:sourceSpan). A new class with no
    # definition must set definition_status='absent-in-source' (PC-9).
    definition: Optional[str] = Field(
        None, description="Genus-differentia definition of a new class")
    source_span: Optional[str] = Field(
        None, description="Verbatim source text supporting this entity")
    definition_status: Optional[Literal["absent-in-source"]] = None
    # QS-D3: IRI of an existing near-synonym class the text distinguishes this
    # new class from (bfoagent:distinctFrom). Required by PC-10 on a key clash.
    distinct_from: Optional[str] = None
    # QS-D8: individual made up as an illustration rather than a referent of
    # the text; written to examples.owl instead of the working ontology.
    illustrative: bool = False
    # SPEC-legal-drafting.md 3.3: legal-genre provenance, set by the
    # orchestrator from the claim (never by the proposer). source_span then
    # holds the verbatim quote; claim_text keeps the paraphrase apart.
    source_locator: Optional[str] = None
    source_act: Optional[str] = None
    claim_text: Optional[str] = None
    # Q1: a "can" relation the text states as a possibility, kept as an
    # annotation (bfoagent:possibleRelation) instead of a class-level axiom.
    possible_relations: list[str] = []
    # Measured bounds stated in the source (any genre), written as datatype
    # restrictions so the reasoner can test them (app/quantities.py).
    quantity_constraints: list[QuantityConstraint] = []
    # The source gives necessary AND sufficient conditions ("X means Y",
    # "an X is a Y that ..."): the write path adds an owl:equivalentClass of
    # the parent and this proposal's restrictions on the class, so the
    # reasoner can classify instances, not only check them.
    defined: bool = False
    # SPEC-extraction-precision 4.3: the evidence tier of the source that
    # states this entity's definition (binding | guidance | primary research
    # | secondary | other). Clamped by provenance stamping to the claim's
    # source tier: a definition is never credited above the tier that states it.
    evidence_tier: Optional[Literal["binding", "guidance", "primary research",
                                    "secondary", "other"]] = None


class Relation(BaseModel):
    """A proposed triple (subject, predicate, object)."""
    s: str = Field(..., description="Subject IRI")
    p: str = Field(..., description="Predicate IRI (BFO relation or rdfs:subClassOf)")
    o: str = Field(..., description="Object IRI or literal")
    rationale: str
    # QS-A3: how a class-to-class object-property relation is read. None
    # means the proposer did not say; the write path then defaults to 'some'
    # and marks the restriction bfoagent:quantifierDefaulted.
    quantifier: Optional[Literal["some", "only", "value"]] = None

    @field_validator("quantifier", mode="before")
    @classmethod
    def _lenient_quantifier(cls, v):
        # An unrecognised quantifier must not invalidate the whole proposal;
        # treat it as unstated (the write path records the default).
        v = (v or "").strip().lower() if isinstance(v, str) else None
        return v if v in ("some", "only", "value") else None


class Proposal(BaseModel):
    """The full structured output of one proposer turn."""
    proposal_id: str = Field(default_factory=lambda: _new_id("prop"))
    session_id: str
    utterance: str
    entities: list[Entity] = []
    relations: list[Relation] = []
    open_questions: list[str] = []
    rationale_summary: str = ""
    created_at: str = Field(default_factory=_now_iso)

    # Populated by the orchestrator after reasoner check
    reasoner_verdict: Optional[Literal["consistent", "inconsistent", "error"]] = None
    reasoner_detail: Optional[str] = None

    # Populated by the coherence gate (app/coherence_gate.py).
    gate_outcome: Optional[Literal["accept", "repair", "reject"]] = None
    gate_tier: Optional[Literal["none", "construction", "lint", "reasoner"]] = None
    gate_reason: Optional[str] = None
    gate_policy_action: Optional[str] = None


class ProposeRequest(BaseModel):
    utterance: str
    session_id: Optional[str] = None


class CommitRequest(BaseModel):
    proposal_id: str
    session_id: str
    # User may edit the proposal before committing; send the full edited Proposal.
    proposal: Proposal
    user_decision: Literal["accept", "accept_with_edits", "reject"] = "accept"
    user_notes: Optional[str] = None


class QueryRequest(BaseModel):
    question: str
    session_id: Optional[str] = None
    ontology: Optional[str] = None


class QueryResponse(BaseModel):
    question: str
    answer: str
    grounded: bool
    referenced_iris: list[str] = []
    missing_iris: list[str] = []


class GraphStats(BaseModel):
    num_classes: int
    num_individuals: int
    num_object_properties: int
    num_axioms: int
    recent_additions: list[dict]
