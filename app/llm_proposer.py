"""LLM proposer: turns an utterance into a structured BFO-typed proposal.

The design principle: the LLM never commits anything. It proposes structured,
typed JSON that the user reviews and the reasoner validates.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Optional

from anthropic import Anthropic

from .config import (
    ANTHROPIC_API_KEY,
    ANTHROPIC_MODEL,
    CACHE_TTL,
    LLM_CALL_TIMEOUT_SECONDS,
    PROPOSER_TEMPERATURE,
    require_api_key,
)
from . import config
from . import content_quality
from .cached_client import Usage, cache_control, summarize

log = logging.getLogger(__name__)


def _sampling_kwargs(model: str) -> dict:
    """Claude 5-generation models reject non-default sampling params with a
    400, so PROPOSER_TEMPERATURE only applies to the 4.x models."""
    if re.match(r"claude-(opus|sonnet|haiku)-4", model):
        return {"temperature": PROPOSER_TEMPERATURE}
    return {}
from .schema import Proposal


# BFO top-level categories the proposer should lean on. Keeping this in the
# prompt means the proposer is forced to classify against something concrete
# even if the full BFO class list is not passed in.
BFO_PRIMER = """
BFO 2020 top-level categories (fragment, label, gloss):

CONTINUANT (BFO_0000002): persists through time, maintains identity
  Independent continuant (BFO_0000004): does not inhere in or depend on another
    Material entity (BFO_0000040): has mass and spatial extent; e.g. a person, a document, a building
    Immaterial entity (BFO_0000141): spatial regions, sites, boundaries
      Site (BFO_0000029): a place like a courtroom, a jurisdiction, a room
  Specifically dependent continuant (BFO_0000020): inheres in exactly one bearer
    Quality (BFO_0000019): a measurable property; e.g. height, color, a specific legal status-as-quality
    Realizable entity (BFO_0000017)
      Role (BFO_0000023): externally grounded; e.g. 'mother', 'judge', 'legal person'
      Disposition (BFO_0000016): internally grounded; e.g. fragility, the capacity to contract
  Generically dependent continuant (BFO_0000031): information/patterns that can be copied;
    e.g. the text of a statute, a contract's content, a software program

OCCURRENT (BFO_0000003): unfolds in time
  Process (BFO_0000015): a happening; e.g. a trial, a contract formation, a lifetime
  Temporal region (BFO_0000008): e.g. 'the year 2026'
  Spatiotemporal region (BFO_0000011)

Key BFO 2020 object properties (use THESE exact predicates; the RO_ aliases
are obsolete under BFO 2020 and are rejected):
  BFO_0000176  continuant part of     (continuant part -> continuant whole)
  BFO_0000178  has continuant part    (continuant whole -> continuant part)
  BFO_0000132  occurrent part of      (occurrent part -> occurrent whole)
  BFO_0000117  has occurrent part     (occurrent whole -> occurrent part)
  (BFO_0000050/BFO_0000051 'part of'/'has part' are NOT BFO 2020 and are rejected.)
  BFO_0000197  inheres in          (specifically dependent continuant -> bearer)
  BFO_0000196  bearer of           (bearer -> specifically dependent continuant)
  BFO_0000054  realized in         (realizable entity -> process)
  BFO_0000055  realizes            (process -> realizable entity)
  BFO_0000056  participates in     (continuant -> process)
  BFO_0000057  has participant     (process -> continuant)
  BFO_0000058  is concretized by   (GDC -> SDC/process)
  BFO_0000059  concretizes         (SDC/process -> GDC)
  BFO_0000066  occurs in           (process -> site/material entity)
  BFO_0000108  exists at           (entity -> temporal region)
  rdfs:subClassOf                  (class -> class)
  rdf:type                         (individual -> class)
"""


PROMPT_TEMPLATE = """You are a BFO-grounded ontology proposer. You never assert anything without typing it against Basic Formal Ontology (BFO 2020). Your output is strict JSON, no prose.

{bfo_primer}

You are building a persistent, consistency-checked knowledge graph through dialogue. The user will make natural-language statements and questions. For each utterance, you propose candidate additions to the graph. A reasoner (HermiT) will validate your proposal before anything is committed, and a human will confirm or edit.

CORE PRINCIPLE - ANCHOR, DON'T REGENERATE:
You select from BFO's fixed vocabulary; you do not invent ontology. The single
most common failure is minting a flat new class for every noun, producing
thousands of classes and almost no relations. Resist it. Most of what a
sentence asserts is better expressed as INDIVIDUALS typed to a kind plus
OBJECT-PROPERTY ASSERTIONS between them, not as new classes. A turn that emits
only new `subClassOf` edges and no object-property relations is almost always
wrong.

RULES:
1. Every entity MUST have a `bfo_type` that is a real BFO 2020 fragment (e.g.
   BFO_0000040). No untyped entities.
2. Reuse before minting. Search the existing classes/individuals below and set
   `is_new=false` with `existing_iri` when one fits. Mint a new class ONLY when
   the term denotes a genuine repeatable kind that (a) no existing class covers
   and (b) cannot be expressed as a BFO class expression. When in doubt, do not
   mint; prefer an individual or a property assertion.
3. Particulars are individuals; kinds are classes. A specific statute, person,
   court, or event is an individual typed to a class. Only recurring universals
   become classes. Lean toward individuals.
4. EMIT RELATIONS. For every entity you introduce, assert how it connects to
   the others using the BFO object properties above (inheres in, bearer of,
   realized in, participates in, part of, ...). Prefer a relation triple over a
   new class. This is mandatory, not optional.
   When BOTH ends of an object-property relation are classes, add
   "quantifier": "some" (every s stands in p to some o), "only" (s stands in
   p only to o's) or "value" (the object is a specific individual). Between
   two individuals, omit it. Never put a sentence or gloss in "o"; object
   slots hold one IRI.
5. NEVER name a class for an absence, lack, failure, or negation
   (no `AbsenceOf...`, `LackOf...`, `Non...`, `Invalid...`, `Failure...`).
   Model absence as the relevant contradiction/defect asserted on an
   individual, or as a restriction (e.g. `not (BFO_0000196 some X)` /
   cardinality 0), never as a primitive class.
6. NEVER bake a relation into a class name (no `NormAlignmentWithRule`,
   `XDependencyRelation`, `PartOfY`). The meaning is a triple: emit
   `X someProperty Y` using a BFO object property. Class names are simple genus
   terms, not sentences.
7. A person bearing a social function (mother, judge, CEO) is the person (a
   material entity, BFO_0000040) PLUS a role (BFO_0000023) they bear. Emit the
   role as an entity and connect it with `BFO_0000196` (bearer of) /
   `BFO_0000197` (inheres in) and `BFO_0000054` (realized in) to the process.
8. Be conservative. If the utterance asserts no new ontological commitment,
   return empty `entities`/`relations` and explain in `rationale_summary`.
9. When minting IRIs, use `working:LocalName`, CamelCase, a SINGLE simple genus
   token where possible (`Norm`, not `LegalNormConcept`).
10. A dependent continuant must CONSTRAIN, not just classify, and the
    constraint is an emitted relation - not prose. When you type something as a
    quality, emit `BFO_0000197` (inheres in) to the independent continuant that
    bears it. When you type something as a role/disposition/function, emit
    `BFO_0000054` (realized in) to the process it is realized in (and for
    function vs disposition note in the rationale whether the bearer was
    engineered/selected for it). Put residual uncertainty in `open_questions`.
11. If you genuinely need a primitive BFO cannot express and no class
    expression covers, DO NOT mint it. Note it in `open_questions` prefixed
    with "KEXT:" (a kernel-extension request for human review) and proceed
    without it.
12. DIFFERENTIAL EXCLUSION. When the source asserts that A is not a B, that A
    excludes B, or that A is "not better explained by" B, emit
    `{{"s": "working:A", "p": "rdfs:subClassOf", "o": "not working:B"}}`.
    When the exclusion is mutual, also emit
    `{{"s": "working:A", "p": "owl:disjointWith", "o": "working:B"}}`.
    The `o` value `"not working:B"` is the ONLY sanctioned negation syntax:
    NEVER write `owl:complementOf`, brackets, or any boolean operator as part
    of an IRI or class name.
13. SHARED CRITERIA. A symptom, criterion, or manifestation that can occur in
    more than one condition (fatigue, insomnia, poor concentration, sleep
    disturbance, psychomotor change, ...) is ONE class: mint it once with a
    general name and REUSE it (`is_new=false` + `existing_iri`) in every later
    condition that references it -- check REUSE CANDIDATES below first. A
    condition is NEVER `subClassOf` its symptom (that says the condition IS
    the symptom). Type the manifestation as a process (BFO_0000015) and link
    the condition to it with an existential restriction:
    `{{"s": "working:MajorDepressiveDisorder", "p": "rdfs:subClassOf",
    "o": "bfo:BFO_0000054 some working:Fatigue"}}` (the disposition is
    realized in such a process). The `o` form `"PROP some FILLER"` is the
    sanctioned restriction syntax.
14. DISEASE / DISORDER / CONDITION ANCHORING (OGMS-under-BFO). A disease,
    disorder, syndrome, or pathological condition is a DISPOSITION
    (BFO_0000016) borne by an organism, realized in pathological processes.
    Type it `BFO_0000016` and NEVER also as a material entity (BFO_0000040)
    or a process (BFO_0000015) -- those BFO categories are pairwise disjoint,
    so a class carrying two of them is rejected outright. One class, one
    top-level BFO category. Separate the three senses a disease term blurs,
    each its OWN class with its OWN single type:
      - the CONDITION itself ("hepatitis E", "tuberculosis" as the disorder)
        -> disposition (BFO_0000016);
      - the pathological/infectious PROCESS ("the infection", "the acute
        episode", inflammation) -> process (BFO_0000015);
      - the causal AGENT / pathogen ("Mycobacterium tuberculosis", a virus,
        a parasite) -> material entity (BFO_0000040).
    If you relate them, use ONLY the restriction syntax from rule 13
    (`"o": "bfo:BFO_0000054 some working:TheProcess"`) -- NEVER subclass a
    class directly to a bare property id like `bfo:BFO_0000054` (that is
    rejected). Relating the three is optional; typing each with one correct
    category is what matters. An anatomical structure or whole organism is a
    material entity (BFO_0000040).
15. CLASS NAMES ARE SHORT ATOMS. A class name (the IRI local part) is a
    single concept in CamelCase, ideally 2 and at most 3 meaningful tokens:
    `Smallpox`, `HepatitisE`, `VariolaVirus`, `CommonWart`. Put the full
    verbatim source term in `rdfs:label`, NOT in the name. NEVER fuse a
    description into the name: no `HumanPapillomavirusInfectionOfEpidermis`,
    no `AcuteHepatitisEVirusInfection` -- names with 4+ fused tokens are
    rejected. NEVER bake a relation word (Of, In, By, Due, Caused, Associated,
    Related) or a numeric/type qualifier suffix (`Type2`, `SubtypeB`) into the
    name; express those as separate classes or property assertions.
16. A REALIZABLE IS NOT A BEARER. A class grounded as a disposition, role,
    quality, or function (a specifically dependent continuant) must NOT also be
    asserted to *bear* a realizable -- no `bearer of` (BFO_0000196),
    `has disposition` (RO_0000091), `has role` (RO_0000087), or `has function`
    (RO_0000085) with such a class as subject. It IS the realizable; a
    realizable *inheres in* its bearer (`inheres in`, BFO_0000197), it does not
    bear one. An independent continuant (e.g. a material entity) that bears a
    realizable must relate to it with the relation whose range matches the
    realizable's TYPE: `has role` for a role, `has disposition` for a
    disposition, `has function` for a function -- never a mismatched one (a role
    reached by `has disposition` is rejected).
17. DEFINE EVERY NEW CLASS FROM THE TEXT. Each new class carries a
    `definition` in genus-differentia form, "A <parent label> that ...", where
    the genus is the label of its asserted parent, and a `source_span` quoting
    the text it is drawn from. If the text gives no definition, set
    `definition_status` to "absent-in-source" and leave `definition` null.
    Never invent a definition the text does not support.
18. REUSE BEFORE MINTING. If a REUSE CANDIDATE (below) or an existing class
    names the same concept -- same words once suffixes like Process,
    Disposition, Quality, Role, Legal, Act are ignored -- reuse its IRI
    (is_new=false, existing_iri). Mint a new class beside it only when the text
    distinguishes the two: then set `distinct_from` to the existing IRI and
    quote the distinguishing text in `source_span`.
19. ONE CATEGORY PER NOUN. Do not mint disposition, process and quality
    variants of one noun (Recognition, RecognitionDisposition,
    RecognitionProcess, RecognitionQuality). Mint the one BFO category the
    text supports; mint a realizable/realization pair only when the
    source_span names or describes the realization.
20. LABELS ARE NAMES ONLY. Never put "(reuse)", "(instance)", "(class)",
    "(example ...)" or an "example" prefix in a label; reuse is expressed by
    reusing the IRI. An individual you make up to illustrate a class, rather
    than one the text refers to, sets `illustrative: true`.
21. NUMBERS ARE AXIOMS, NOT PROSE. When the text bounds a measurable
    attribute with a number and a unit ("weighing less than 55 pounds",
    "not exceeding 4 g per day", "at least 18 years of age", "a tolerance of
    at most 0.05 mm", "within 10 calendar days"), add a `quantity_constraints`
    entry on the class the bound constrains: the measured `quality` (reuse an
    existing quality class by IRI if there is one), the `comparator` exactly
    as the text words it (less than = lt, not more than / at most / up to /
    within / or less = le, more than / exceeds = gt, at least / not less than
    / or more = ge, between = range), the `value` (and `value_high` for a
    range) and the `unit`. A bound on something that takes part in a process
    (the aircraft in a flight) uses path "participant" with the participant
    class. A bound that limits what may be DONE ("may not exceed 87 knots",
    "no more than 4 g per day", "within 10 days of") rather than what makes
    something a kind sets `constrains: "conduct"`; the write path then also
    mints the class of its violations. When the prompt lists STATED
    QUANTITIES, each bounded one must be encoded. Keep the number in the
    definition too, but never ONLY there.
22. DEFINITIONS THAT DEFINE ARE EQUIVALENCES. When the text gives
    necessary AND sufficient conditions ("X means ...", "X is defined as
    ...", "X refers to ...", "an X is a Y that ..." stated as a definition),
    set `defined: true` on X and state every differentia as a relation or a
    quantity constraint on X, so the reasoner can classify instances into X.
    A text that only says every X is a Y, or gives a necessary condition, is
    not a definition: leave `defined` false. A class's `source_span` must be
    the passage that names and defines THAT term; if the source uses the
    term without defining it, set definition_status "absent-in-source"
    rather than crediting another passage.

23. AGENT NOUNS ARE ROLES. When the text names a party by what it is
    designated, appointed, authorized or acting as ("X means a person who is
    designated ...", "acting as", "in command", "holder of", owner, operator,
    applicant, observer, pilot, trustee, investigator), emit a ROLE class
    (bfo_type BFO_0000023) with a relation `inheres in` (BFO_0000197) to some
    human being or organization. If the text names the designation or
    appointment, add the conferral act (lof:ODP002_0001002 role conferral act,
    `confers` lof:ODP002_0001100 the role). NEVER make the role a subclass of
    person, human being, organization or any material entity. The duties,
    claims and powers that go with the role are `held by`
    (lof:ODP003_0001100) the role's HOLDER -- a material entity that bears
    (BFO_0000196) the role (P-2) -- because `held by` ranges over material
    entities and a role is not one.
    GOOD: "Visual observer means a person who is designated by the remote
    pilot in command to assist ..." ->
      working:VisualObserver  bfo_type BFO_0000023 (role)
      working:VisualObserver  BFO_0000197 (inheres in)  working:HumanBeing
      working:VisualObserverDesignation  bfo_type lof:ODP002_0001002,
        lof:ODP002_0001100 (confers) working:VisualObserver
      working:VisualObserverHolder  parent working:HumanBeing,
        BFO_0000196 (bearer of) working:VisualObserver
      working:VODuty  lof:ODP003_0001100 (held by)  working:VisualObserverHolder
    BAD: working:VisualObserver rdfs:subClassOf working:Person (a role is not
    a kind of person), or working:VODuty held by working:VisualObserver
    (a role cannot hold a position): both make the proposal inconsistent.

24. ALTERNATIVES ARE UNIONS. "one of the following", "either ... or", "any of
    the following", "(1) ...; or (2) ...", "unless ... or ...": the claim's
    content is ONE disjunction. Write ONE position (or condition, or
    definition) whose content class is the owl:unionOf of the alternatives,
    e.g. `{{"s": "working:RecencyRequirementMet", "p": "owl:equivalentClass",
    "o": "working:PassedInitialTest or working:PassedRecurrentTest or
    working:CompletedTraining"}}` -- never one obligation per alternative.
    The same for eligibility conditions, exceptions and sanction lists.

25. EXCEPTIONS AND PURPOSES ARE NOT NORMS. Text after "unless", "except",
    "if", "provided that" is a condition or exception of its parent norm:
    model it as what the norm is triggered by (lof:ODP004_0001102) or as an
    exception restriction on the parent's content, never as a standalone duty.
    Text after "in order to", "so as to" is the parent norm's purpose (an
    annotation or an is-about link), never separate "must" claims. When the
    claim shows a STRUCTURE (lead-in and limbs), build exactly that: one norm
    and its union or exception.

26. LIMITS ARE DUTIES, NOT KINDS. "must be no less than", "may not exceed",
    "cannot be higher than", "must not be more than" bound CONDUCT: give the
    quantity_constraints[] entry "constrains": "conduct" so it yields a
    violation class and a duty -- never a bound that every member of the
    bearer class has. Encode every such number (87 knots, 400 feet, 3 statute
    miles). Never put a quantity bound on a duty, power, disability, role or
    legal content class: put it on the process the duty regulates (the
    duty's lof:ODP004_0001103 directed-at / BFO_0000054 realized-in target).
    "A, B, or C must ..." states one duty per party: one position class per
    party, each with ONE held-by (lof:ODP003_0001100 is functional). "No X will
    be issued" / "the Administrator may not authorize" bar an official act: a
    disability (lof:ODP003_0001008) of the official or a limit on the power
    (lof:ODP003_0001005), never "not X". "X means an A and its ..." makes X a
    system with A as a part (BFO_0000178 some A); X is not a subclass of A.
    Mark a class "defined" only when every differentia of the text's
    definition is a parent, relation or bound in this proposal.

CURRENT WORKING ONTOLOGY CONTEXT:

Existing working classes:
{working_classes}

Known individuals:
{known_individuals}

USER UTTERANCE:
\"\"\"{utterance}\"\"\"

REUSE CANDIDATES (existing classes lexically matching this utterance; reuse
these with is_new=false instead of minting a near-duplicate):
{relevant_classes}

Respond with ONLY a JSON object matching this schema:

{{
  "entities": [
    {{
      "label": "...",
      "iri_suggestion": "working:Name or bfo:BFO_00000xx",
      "bfo_type": "BFO_00000xx",
      "bfo_label": "...",
      "kind": "individual" or "class",
      "parent_class": null or "working:..." or "bfo:BFO_...",
      "rationale": "...",
      "is_new": true or false,
      "existing_iri": null or "full IRI if reusing",
      "definition": null or "A <parent label> that ... (new classes)",
      "source_span": null or "verbatim supporting text",
      "definition_status": null or "absent-in-source",
      "distinct_from": null or "IRI of an existing near-synonym the text distinguishes",
      "illustrative": false,
      "defined": false or true (the text gives necessary and sufficient conditions, rule 22),
      "quantity_constraints": [
        {{"quality": "takeoff weight", "quality_iri": null or "working:...", "quality_bfo": "BFO_0000019",
          "comparator": "lt|le|gt|ge|eq|range", "value": 55, "value_high": null, "unit": "pound",
          "path": "bearer" or "participant", "participant": null or "working:...",
          "constrains": "kind" or "conduct",
          "source_span": "verbatim text of the bound"}}
      ]
    }}
  ],
  "relations": [
    {{
      "s": "working:...",
      "p": "bfo:BFO_... or rdfs:subClassOf or rdf:type or owl:disjointWith",
      "o": "working:... or bfo:BFO_... -- or, on a subClassOf edge only, 'not working:X' or 'bfo:BFO_xxx some working:X'",
      "quantifier": "some | only | value -- class-level object-property relations only; omit otherwise",
      "rationale": "..."
    }}
  ],
  "open_questions": ["clarifying questions for the user, if any"],
  "rationale_summary": "one-paragraph explanation of your analysis"
}}

Return JSON only. No markdown fences, no commentary."""


class LLMProposer:
    def __init__(self, model: str = ANTHROPIC_MODEL, api_key: str | None = None,
                 on_usage=None):
        """Build a proposer.

        api_key: when None, falls back to the owner key in config (the legacy
            singleton/CLI/test path). When provided (BYOK), all calls bill to it.
        on_usage: optional callback(model, input_tokens, output_tokens) invoked
            after each LLM call so the caller can meter token usage. Resample
            calls go through the same client, so they are captured too.
        """
        if api_key is None:
            require_api_key()
            api_key = ANTHROPIC_API_KEY
        self.client = Anthropic(
            api_key=api_key,
            timeout=(LLM_CALL_TIMEOUT_SECONDS
                     if LLM_CALL_TIMEOUT_SECONDS > 0 else None),
        )
        self.model = model
        self._on_usage = on_usage
        self.ttl = CACHE_TTL
        # Session token accumulator: tracks cache_read / cache_write so the
        # prompt-cache savings are measurable (§9). Same Usage/cost model as the
        # batch CachedAnthropic client, so both report identical numbers.
        self.usage = Usage()

    def _record_usage(self, resp) -> None:
        usage = getattr(resp, "usage", None)
        if usage is None:
            return
        self.usage.add(usage)
        if self._on_usage:
            self._on_usage(
                self.model,
                getattr(usage, "input_tokens", 0) or 0,
                getattr(usage, "output_tokens", 0) or 0,
            )

    def stats(self) -> dict:
        """Cache-hit ratio and $ saved across this proposer's calls (§9)."""
        return summarize(self.usage, self.model, self.ttl)

    def report(self) -> dict:
        """Log the cache savings; returns the stats dict."""
        s = self.stats()
        log.info(
            "prompt-cache: %d calls, hit=%.1f%%, cost=$%.4f (uncached $%.4f), "
            "saved $%.4f (%.1f%%)",
            s["calls"], s["cache_hit_ratio"] * 100, s["cost_usd"],
            s["cost_without_cache_usd"], s["saved_usd"], s["saved_pct"],
        )
        return s

    def propose(
        self,
        utterance: str,
        session_id: str,
        working_classes: list[dict],
        known_individuals: list[dict],
        relevant_classes: list[dict] | None = None,
        extra_rules: str = "",
    ) -> Proposal:
        system, user_message = build_prompt_blocks(
            utterance=utterance,
            working_classes=working_classes,
            known_individuals=known_individuals,
            relevant_classes=relevant_classes,
            ttl=self.ttl,
            extra_rules=extra_rules,
        )

        resp = self.client.messages.create(
            model=self.model,
            max_tokens=config.PROPOSER_MAX_TOKENS,
            **_sampling_kwargs(self.model),
            system=system,
            messages=[{"role": "user", "content": user_message}],
        )
        self._record_usage(resp)

        text = "".join(
            block.text for block in resp.content if getattr(block, "text", None)
        )
        return parse_proposal_response(text, session_id, utterance)

    def answer_grounded(
        self,
        question: str,
        graph_context: str,
    ) -> dict:
        """Answer a question using ONLY the supplied graph context.

        Returns a dict with 'answer' and 'referenced_iris'. The orchestrator
        cross-checks referenced_iris against the actual graph to tag
        grounded vs ungrounded.
        """
        prompt = f"""You are answering a question using only a BFO-grounded knowledge graph. You must NOT use background knowledge. If the graph does not contain enough information to answer, say so explicitly.

GRAPH CONTEXT:
{graph_context}

QUESTION:
{question}

Respond with ONLY a JSON object:
{{
  "answer": "your answer or an explicit refusal",
  "referenced_iris": ["list of IRIs you drew on from the graph"],
  "grounded": true or false
}}

Return JSON only."""

        resp = self.client.messages.create(
            model=self.model,
            max_tokens=2000,
            **_sampling_kwargs(self.model),
            messages=[{"role": "user", "content": prompt}],
        )
        self._record_usage(resp)
        text = "".join(
            block.text for block in resp.content if getattr(block, "text", None)
        )
        return _extract_json(text)


COVERAGE_RULES = """COVERAGE-PROFILE RULES (this ontology models insurance policy wording):
C-1 Type every clause as exactly one of: Grant, Exclusion, Carveback, Condition, Definition
    (subclasses of the coverage kernel Clause; do not invent other clause types).
C-2 A Carveback MUST carry `modifies` naming the Exclusion it modifies. If you cannot
    determine which Exclusion, emit the clause as a FLAG, never guess.
C-3 Model perils as loss-classes DEFINED by the physical features a loss exhibits
    (`exhibits some <Feature>`); do not assert a peril as a bare atomic class.
C-4 Preserve the policy's OWN disjointness claims as owl:disjointWith (e.g. "X are not Y").
    These definitional axioms are what make coherence failures provable; never drop them.
C-5 Wire perils to coverage: a granted peril is a GrantedLoss, an excluded peril an
    ExcludedLoss, a restored peril a RestoredLoss. The kernel derives Covered/Uncovered.
C-6 Bearer discipline: IndemnityObligation inheres in the Insurer role, never in the Policy
    or the Loss. Quote the source clause text verbatim in annotations (public-domain source).
"""


def coverage_rules() -> str:
    """Coverage-aware anchoring rules, appended only for coverage-profile feeds."""
    return COVERAGE_RULES


RECOGNITION_RULES_HEADER = """RECOGNITION-CHAIN RULES (this ontology models a {name}: \
authority={authority}, criteria={criteria}, assessor={assessor}, act={act}, \
effect={effect}, remedy={remedy}):
21. Every entity you propose carries ONE EXTRA FIELD beyond the schema above:
      "recognition_locus": "authority" | "criteria" | "assessor" | "facts"
                         | "act" | "effect" | "remedy" | "none"
    Use "none" for terms that are not links of this institution's chain
    (background biology, geography, artifacts). Never omit the field.
22. Anchor each locus to its BFO category. A term whose locus and BFO type
    disagree is rejected before it reaches the reasoner:
{anchors}
23. The chain itself is NOT a set of classes to mint. Do not create classes
    named "Authority", "Criteria", "Recognition Act", "Remedy" or the like:
    the locus is an annotation on the domain terms the source actually names.
24. A conferred status is a realizable dependent continuant borne by the
    entity that receives it -- never a quality of that entity, and never the
    act that confers it. Keep the act (a process) and the effect (a
    realizable) as distinct terms, related, not merged.
"""


def recognition_rules(profile: dict) -> str:
    """Chain-aware anchoring rules, appended only for institutional feeds.

    ``profile`` is a registry recognition-profile mapping. Returns "" when the
    ontology has no chain, so scientific-reference feeds keep byte-identical
    prompts (prompt cache preserved).
    """
    from . import recognition as rec

    if not profile or not profile.get("has_chain"):
        return ""
    dom = rec.DOMAIN_PROFILES.get(profile.get("domain") or "")
    if dom is None or not dom.has_chain:
        return ""
    anchors = "\n".join(
        f"    - {spec.locus.value}: {spec.anchor_gloss} "
        f"({', '.join(spec.anchors)})"
        for spec in rec.CHAIN
    )
    return RECOGNITION_RULES_HEADER.format(
        name=dom.name.lower(),
        authority=profile.get("authority") or dom.authority,
        criteria=dom.criteria,
        assessor=dom.assessor,
        act=dom.act,
        effect=dom.effect,
        remedy=dom.remedy,
        anchors=anchors,
    )


def build_prompt_blocks(
    utterance: str,
    working_classes: list[dict],
    known_individuals: list[dict],
    relevant_classes: list[dict] | None,
    ttl: str,
    extra_rules: str = "",
) -> tuple[list[dict], str]:
    """Render the proposer prompt into ``(system_blocks, user_message)``.

    Two cache breakpoints + compact context. The ontology snapshot (one
    compact line per term, ~3-4x fewer tokens than indented JSON) is the
    dominant per-call input cost on a feed, so we (a) shrink it and (b) give
    it its own breakpoint so it is a cache READ between commits. The static
    block is instructions + the JSON schema (lifted out of the dynamic tail,
    where it was being re-sent uncached every call). Only the per-claim
    utterance is uncached.

    Shared by the live :meth:`LLMProposer.propose` call and the batch prepare
    pass (``app/batch_propose.py``, SPEC-bfo-agent-speed.md change 5) so both
    produce byte-identical blocks -- batched entries then share the live
    path's prompt-cache prefix (best-effort).
    """
    prompt = PROMPT_TEMPLATE.format(
        bfo_primer=BFO_PRIMER,
        working_classes=_compact_lines(working_classes),
        known_individuals=_compact_lines(known_individuals),
        utterance=utterance,
        relevant_classes=_compact_lines(relevant_classes or []),
    )
    static_system, ontology_block, claim = _split_for_breakpoints(prompt)
    # Coverage-profile feeds append clause-typology rules to the STATIC (cached)
    # block. Default extra_rules="" -> byte-identical to every existing feed, so
    # non-coverage prompt caches are untouched.
    if extra_rules:
        static_system = static_system + "\n\n" + extra_rules
    system = [{
        "type": "text",
        "text": static_system,
        "cache_control": cache_control(ttl),
    }]
    if ontology_block:
        system.append({
            "type": "text",
            "text": ontology_block,
            "cache_control": cache_control(ttl),
        })
    user = claim or prompt
    # QS-D3/QS-F2: reuse-before-mint candidates go in the uncached per-claim
    # tail, so both prompt-cache breakpoints stay byte-identical.
    classes = working_classes or []
    cands = content_quality.utterance_candidates(
        utterance, classes, k=config.REUSE_TOP_K,
        canonical={c.get("iri") for c in classes if c.get("canonical")})
    if cands:
        user = content_quality.format_utterance_candidates(cands) + "\n\n" + user
    return system, user


def parse_proposal_response(text: str, session_id: str, utterance: str) -> Proposal:
    """Parse a proposer completion into a :class:`Proposal`.

    Factored out of :meth:`LLMProposer.propose` so the batch prepare pass
    (``app/batch_propose.py``) parses batched results through the exact same
    path as live calls."""
    data = _extract_json(text)
    return Proposal(
        session_id=session_id,
        utterance=utterance,
        entities=data.get("entities", []),
        relations=data.get("relations", []),
        open_questions=data.get("open_questions", []),
        rationale_summary=data.get("rationale_summary", ""),
    )


def _extract_json(text: str) -> dict:
    """Robustly extract a JSON object from LLM output.

    Handles markdown fences and attempts a best-effort recovery when the
    JSON is truncated (e.g. because the model hit max_tokens mid-output).
    """
    text = text.strip()
    if text.startswith("```"):
        lines = text.split("\n")
        lines = [l for l in lines if not l.strip().startswith("```")]
        text = "\n".join(lines).strip()
    start = text.find("{")
    if start == -1:
        raise ValueError(f"No JSON object found in LLM output:\n{text[:500]}")
    end = text.rfind("}")
    if end != -1:
        try:
            return json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            pass  # fall through to truncation recovery

    # Truncation recovery: try to parse what we can by closing open
    # brackets/braces and stripping trailing garbage. Works for the common
    # case where max_tokens cut off a long answer string.
    import re
    snippet = text[start:]
    # Close an unterminated string (odd number of unescaped quotes)
    quotes = len(re.findall(r'(?<!\\)"', snippet))
    if quotes % 2 == 1:
        snippet = snippet + '"'
    # Balance braces and brackets
    snippet += "}" * max(0, snippet.count("{") - snippet.count("}"))
    snippet = snippet.rsplit(",", 1)[0]  # drop trailing partial field
    snippet += "}" * max(0, snippet.count("{") - snippet.count("}"))
    try:
        return json.loads(snippet)
    except json.JSONDecodeError:
        raise ValueError(
            f"No parseable JSON object in LLM output (possibly truncated):\n{text[:500]}"
        )


def _local_name(ref: str) -> str:
    s = (ref or "").split("#")[-1]
    return s.split("/")[-1]


def _compact_lines(items: list[dict]) -> str:
    """Render classes/individuals as one compact line each instead of indented
    JSON, dropping the repeated namespace.

    On a feed this ontology snapshot is the dominant per-call *uncached* input
    (40 classes + 40 individuals as full ``{"iri","label","parents"}`` dicts is
    ~4k tokens). The same information as ``Label [Name] <: Parents`` is ~3-4x
    smaller, which directly cuts the per-call input bill -- the genuine win, more
    than caching, since this content changes whenever a claim commits.
    """
    if not items:
        return "(none)"
    lines = []
    for it in items:
        name = _local_name(it.get("iri") or it.get("label") or "")
        label = it.get("label") or name
        rel = it.get("parents") or it.get("types") or []
        rel = ", ".join(_local_name(r) for r in rel)
        head = name if label == name else f'{name} "{label}"'
        lines.append(f"- {head}" + (f" <: {rel}" if rel else ""))
    return "\n".join(lines)


def _split_for_breakpoints(full_prompt: str) -> tuple[str, str, str]:
    """Split the rendered prompt into (static, ontology, claim) for two cache
    breakpoints.

    The JSON schema sits at the END of the template, so today it is re-sent
    uncached on every call. We lift it into the static head, so the static block
    is instructions + schema (one stable cached prefix), the ontology snapshot is
    a second cached block (changes only when a claim commits -> a cache READ in
    between), and only the per-claim utterance is uncached.
    """
    onto_m = "CURRENT WORKING ONTOLOGY CONTEXT:"
    claim_m = "USER UTTERANCE:"
    schema_m = "Respond with ONLY a JSON object matching this schema:"
    i, j, k = (full_prompt.find(onto_m), full_prompt.find(claim_m),
               full_prompt.find(schema_m))
    if not (0 <= i < j < k):
        # Markers missing/reordered: degrade to the old single-breakpoint split.
        static, dynamic = _split_for_caching(full_prompt)
        return static, "", dynamic
    head = full_prompt[:i].rstrip()
    ontology = full_prompt[i:j].rstrip()
    claim = full_prompt[j:k].rstrip()
    schema = full_prompt[k:].rstrip()
    return head + "\n\n" + schema, ontology, claim


def _split_for_caching(full_prompt: str) -> tuple[str, str]:
    """Split the fully-rendered proposer prompt into (static_system, dynamic_user).

    The static part contains everything up to and including the
    "CURRENT WORKING ONTOLOGY CONTEXT:" header boundary. The dynamic
    part contains the current graph summary and the user utterance,
    which changes every call and cannot be cached.
    """
    marker = "CURRENT WORKING ONTOLOGY CONTEXT:"
    idx = full_prompt.find(marker)
    if idx == -1:
        # Fallback: don't split, whole thing becomes user message.
        return "", full_prompt
    static = full_prompt[:idx].rstrip()
    dynamic = full_prompt[idx:]
    return static, dynamic

