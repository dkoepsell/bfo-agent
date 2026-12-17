# SPEC: extraction precision for any source text

Status: draft, 16 Dec 2026. Branch `eval/cfr107-precision`.

## 0. Goal and how it is measured

bfo-agent should extract a BFO ontology from any text (a regulation, a
scientific paper, a clinical guideline, an engineering standard, a
philosophical work) with the precision of a careful hand-built ontology:
every defined term defined from the passage that defines it, every measured
bound encoded so the reasoner can test it, every "X means ..." written as a
class the reasoner can classify into, and nothing attributed to a passage that
does not say it.

"Precise" is measured, not asserted. `scripts/precision_scorecard.py` scores
a run against a gold set; each corpus brings its own gold. The first gold is
14 CFR Part 107 (`evaluation/legal/cfr107/`), built from a hand-made BFO/LOF
reference ontology checked with HermiT. Further gold sets are section 6.

## 1. Done on this branch

| # | Change | Where | Genre |
|---|---|---|---|
| 1 | Measured bounds parsed from text: value, unit (mass, length, speed, time, energy, pressure, temperature, volume, dose, concentration, money, percent, data), comparator (lt, le, gt, ge, eq, range), including spelled numbers, space-separated thousands and comparators phrased away from the number ("within the previous 24 calendar months") | `app/quantities.py` | any |
| 2 | `Entity.quantity_constraints` and `Entity.defined` in the proposal schema | `app/schema.py` | any |
| 3 | Write path: a bound becomes `C ⊑ bearer_of some (Q ⊓ hasValueIn<Unit> some decimal[facet v])` (or through a participant); a defined entity gets `owl:equivalentClass` of its named parents and this proposal's restrictions. Both are recorded in `AppliedDelta` and roll back exactly | `app/ontology_manager.py` | any |
| 4 | Proposer rules 21 (numbers are axioms, not prose) and 22 (definitions that define are equivalences), with the new fields in the output schema | `app/llm_proposer.py` | any |
| 5 | Linter PC-19: a bounded quantity in a source span that no constraint encodes is a violation, with a rewrite naming comparator, value and unit. PC-20: a span of the form "<term> means / is defined as / refers to / denotes ..." whose class is not `defined` is a violation. Both on by default (`QS_REQUIRE_QUANTITIES`, `QS_REQUIRE_DEFINED_CLASSES`) | `app/construction_linter.py`, `app/config.py` | any |
| 6 | eCFR XML is recognised (it was read as XHTML and every section heading was dropped); "§ 107.31" opens locator `sec_107.31` (every CFR section had collapsed into `sec_107`); CFR parts are detected as acts ("14 CFR 107") | `app/legal_source.py` | legal |
| 7 | Domain-general scorer: units, definitions (with misattribution of terms the source leaves undefined), equivalences, measured bounds (value and facet, with violation-class duals), attribution (does the cited unit contain the term), reasoner competency tests; legal sections (positions, roles, acts, cross-references, cross-act contradictions) run only when the gold has them | `scripts/precision_scorecard.py` | any |
| 8 | Part 107 benchmark: source fetcher with SHA-256 manifest, gold built from the reference, degraded profiles that reproduce each known pipeline limit | `evaluation/legal/cfr107/` | legal |

Tests: `tests/test_quantity_bounds.py` (parser across genres; HermiT
classifies a 2 lb drone as a small unmanned aircraft and not a 60 lb one
through the pipeline's own write path; dry run leaves no trace; PC-19 and
PC-20), `tests/test_legal_cfr.py`, `tests/test_precision_scorecard.py` (a
clinical passage). Full suite: 1142 passed, 8 skipped.

## 2. What the scorer says today (simulated)

The pipeline cannot be run from the build environment (no model key; eCFR
not reachable), so section 1's changes are untested end to end. The degraded
profiles show what the scorer does with each limit the code had before this
branch:

| Profile | Index | What drops |
|---|---|---|
| reference | 1.00 | nothing |
| no equivalences | 0.80 | equivalence 0.0; competency 0.25 |
| no datatype restrictions | 0.74 | bounds 0.0; competency 0.50 |
| collapsed locators | 0.86 | definition sources 0.10 |
| no section-level content | 0.91 | units 0.79; cross-references 0.0 |
| misattributed definition | 0.98 | one misattribution reported |
| all of the above but misattribution (pipeline before this branch) | **0.21** | |

The reference scores 1.0 partly by construction, since the gold is derived
from it. What the table shows is that each defect moves its own metric.

## 3. Acceptance (run on the server, per gold set)

A run passes when all of these hold:

| Metric | Threshold |
|---|---|
| `precision_index` | ≥ 0.90 |
| `units.recall` | 1.00 |
| `definitions.source_accuracy` | ≥ 0.95, and `definitions.misattributed` empty |
| `equivalence.recall` | ≥ 0.90 |
| `numeric.facet_accuracy` | ≥ 0.90 |
| `attribution.accuracy` | ≥ 0.95 |
| `competency.pass_rate` | 1.00 |
| `positions.fully_correct` (legal golds) | ≥ 0.85 |
| run-to-run variance over 3 runs | index spread ≤ 0.05 |

```
python -m evaluation.legal.cfr107.fetch_sources --date 2026-12-01
# extract sources/14cfr107.txt in the legislation genre, curated mode, export run.owl
python scripts/precision_scorecard.py run.owl \
    --gold evaluation/legal/cfr107/gold_legal.json \
    --source evaluation/legal/cfr107/sources/14cfr107.txt \
    --with ontology/kernels/lof/bfo_import.owl ontology/kernels/lof/lof-odp-00*-base.owl \
    --reasoner --json card.json \
    --fail-on "precision_index<0.9" --fail-on "numeric.facet_accuracy<0.9" \
    --fail-on "competency.pass_rate<1"
python scripts/extraction_scorecard.py run.owl --gold evaluation/legal/cfr107/gold.json --reasoner
```

## 4. Remaining work (for Claude Code), in order

**Status 2026-12-16: 4.1-4.6 implemented** (tests:
`tests/test_extraction_precision_remaining.py`). 4.1 `quantities.stated_block`
via `orchestrator._stated_quantities` (`PROPOSER_STATED_QUANTITIES`); 4.2 PC-21
in `construction_linter._check_attribution` (`QS_REQUIRE_ATTRIBUTION`; finding
in faithful mode); 4.3 `app/evidence.py`, `Entity.evidence_tier`,
`bfoagent:evidenceTier` / `bfoagent:undefinedInSource`, tiered scoped senses
ledgered as K-B2; 4.4 `app/cross_refs.py` (designators, `citationStatus`,
`cross_references.json` inventory, audit in `/extract/prepare`); 4.5
`app/text_structure.py` (heading locators for any genre); 4.6
`QuantityConstraint.constrains` and `_add_violation_class`
(`QS_MINT_VIOLATION_CLASSES`). Section 5 decisions kept at their current
defaults; section 6 gold sets not started.

### 4.1 Feed the parser's quantities to the proposer (any genre)
`extractor` claims and `_feed_one_core`: run `quantities.parse` on each
`source_quote`/span and pass the result to the proposer as
`STATED QUANTITIES: ...`, so the proposer places bounds it was shown rather
than ones it must notice. PC-19 stays as the check.

### 4.2 Attribution gate (any genre)
New lint PC-21: an entity whose `definition` is given and whose
`source_span` (or located unit) does not contain the definiendum, or a
synonym the span introduces, is rejected in curated mode with "quote the
passage that defines the term". This is the check that would have caught the
reference's own early error (AIS Level 3 credited to 14 CFR 107.3, which does
not define "serious injury").

### 4.3 Undefined terms and evidence tiers (any genre)
- Record, per source, the terms it uses in a condition or criterion but never
  defines (`meta:undefinedInSource`). A term defined only by a weaker source
  (agency guidance, a review article, a glossary) keeps that source's tier on
  the definition (`meta:evidenceTier`: binding | guidance | primary research |
  secondary | other), and a definition is never credited to a higher tier
  than the one that states it.
- Two sources defining one term differently produce scoped senses under a
  shared general class (SPEC-legal-drafting §5.2), now also when one sense
  comes from a lower tier. The kernel then types the pair as K-B2 at the
  locus where the term does its work (the Part 107 / 49 CFR 830 "serious
  injury" case is the worked example: `reference/sool-kb2-serious-injury.ttl`).

### 4.4 Cross-references (legal and scholarly)
Extract internal citations ("§ 107.5(a)", "Article 6(1)", "see Section 3",
"(Smith 2019, p. 4)") as designators (LOF ODP-001) that denote the unit they
cite. A designator whose unit is absent, reserved or repealed (ODP-005)
is reported as dangling. Part 107's 107.160(d)(2)(ii) citation of the
repealed 107.5(a) is the test case.

### 4.5 Plain-text section structure (any genre)
`legal_source` now reads eCFR XML and "§ N.N" headings. Extend the same
locator discipline to the philosophy and scientific genres: numbered
sections, "Chapter 3", "3.2 Methods", proposition numbers (Spinoza's
"IP8"), so `meta:sourceLocator` is fine-grained in every genre and the
attribution check has units to test against.

### 4.6 Violation classes for operating limits
When a bound constrains conduct rather than a kind ("may not exceed 87
knots"), also mint the violation class (an operation whose participant
bears groundspeed > 87 kt), as the reference does, so a reasoner can flag a
breach. Applies to dosing limits, safety tolerances and deadlines alike.

## 5. Owner decisions

1. PC-19 and PC-20 are violations (forcing a retry) in both fidelity modes.
   Keep that, or make them findings in faithful mode?
2. Should a bound with no comparator in its span ("500 feet below the cloud",
   comparator three lines up) be a violation or a note? (Now: a note, not
   flagged by PC-19.)
3. The data-property-per-unit convention (`hasValueInPounds`) is simple and
   reasoner-friendly; a CCO-style measurement-ICE pattern is the alternative.
   Keep the convention for now?

## 6. Further gold sets (to make "any text" a measured claim)

Part 107 is one genre. Build at least two more, each about 40 to 80 classes,
in the same format (`units`, `definitions`, `equivalences`, `quantities`,
`competency`, optional legal sections):

1. A scientific source: a methods section or a drug label (definitions,
   doses, ranges, thresholds).
2. A philosophical source: a numbered segment of Spinoza's *Ethics* Part I
   (definitions, axioms, propositions as units; no quantities), which
   exercises equivalences and attribution without numbers.
3. A second legal system: GDPR Arts. 4, 33, 83 (already the §8.2 benchmark
   of SPEC-legal-drafting), to compare EU and US extraction.
