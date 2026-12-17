# Part 107 precision benchmark

14 CFR Part 107 (small unmanned aircraft) as a gold set for
`scripts/precision_scorecard.py` and `scripts/extraction_scorecard.py`.
See `SPEC-extraction-precision.md` for the thresholds a run must meet.

| File | What |
|---|---|
| `reference/p107.ttl` | Hand-built BFO 2020 + LOF ODP-001 to 004 ontology of Part 107 (v0.1.1, 135 classes): 107.3 definitions as equivalences, every numeric limit as a datatype restriction or violation class, 18 duties and 4 powers grounded in their sections, all 58 sections as legal content, the repealed 107.5 and the dangling citation of it in 107.160(d)(2)(ii). HermiT-consistent. |
| `reference/sool-kb2-serious-injury.ttl` | The cross-title K-B2 equivocation on "serious injury" (14 CFR 107.9 vs 49 CFR 830.5), with a witness the reasoner classifies under one reading and provably not the other. |
| `build_gold.py` | Builds `gold.json` (extraction scorecard format) and `gold_legal.json` (precision scorecard) from the reference. Curated lists (definitions and their sources, the 16 numeric limits checked against eCFR on 16 Dec 2026, cross-references, competency tests) are in this file. |
| `fetch_sources.py` | Downloads Part 107, 14 CFR 1.1 and 49 CFR 830.2/830.5 from the eCFR versioner API, converts them with `app.legal_source.to_text`, and writes a SHA-256 manifest. Run it where eCFR is reachable. |
| `degrade.py` | Degraded copies of the reference, one per known pipeline limit, to check the scorer penalizes each. |

```
python -m evaluation.legal.cfr107.build_gold
python -m evaluation.legal.cfr107.fetch_sources --date 2026-12-01
python scripts/precision_scorecard.py run.owl --gold evaluation/legal/cfr107/gold_legal.json \
    --source evaluation/legal/cfr107/sources/14cfr107.txt \
    --with ontology/kernels/lof/bfo_import.owl ontology/kernels/lof/lof-odp-00*-base.owl --reasoner
```

The reference scores 1.0 against its own gold by construction; that checks
the scorer, not the reference. The reference is a research formalization, not
the regulation: where they differ, the CFR is right.
