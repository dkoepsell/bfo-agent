# BFO-Agent

A Basic Formal Ontology (BFO 2020) grounded dialogue agent that extracts
ontological commitments from philosophical text, validates each proposal
against an OWL-DL reasoner (HermiT), and builds a persistent, typed,
reasoner-consistent knowledge graph with provenance to source passages.

## Primary artifact

The pipeline's first applied output is a formal rendering of David R.
Koepsell's *A Structural Ontology of the Law* (forthcoming, Palgrave 2026):

**DOI:** https://doi.org/10.5281/zenodo.19713357

6,881 classes, 1,678 individuals, derived from 6,445 committed claims.
HermiT-consistent under 9 BFO disjointness axioms and 16 property
declarations.

## Key result

On a 20-probe evaluation, the agent refused 0.933 ± 0.058 of questions
outside its graph, against a baseline of 0.100 ± 0.100 (n=3 runs per
condition), demonstrating that persistent typed memory substantially
reduces LLM confabulation on domain-specific questions.

**Certification methodology.** Per-claim commits are guarded by the
structural construction/lint gate plus an in-memory reasoner check — a
sound over-approximation whose full-graph reconciliation is periodic. A
full HermiT consistency-and-satisfiability certificate over the entire
artifact runs every `FULL_VERIFY_EVERY_K` commits (default 250) and,
mandatorily, at job completion before an artifact is finalized, so any
published/final artifact is always fully certified; only the timing of
the full check is amortized, never its presence
(SPEC-bfo-agent-speed.md change 6).

## Live UML view

While a job feeds (or as you commit proposals by hand), the ontology can be
watched growing as a UML class diagram drawn by
[OWL → UML](https://github.com/dkoepsell/OWLtoUML) (`owl2uml`, vendored under
`vendor/owl2uml`). Open **`/uml`** (or the **UML** tab / **Live UML ↗** link in
the workbench).

- Every commit bumps a revision counter on the ontology manager; a
  Server-Sent Events stream (`/graph/uml/stream`) announces it and the page
  fetches a fresh drawing (`/graph/uml`). The drawing is made from the
  in-memory graph, so it is current even when saves are amortized.
- Small ontologies (up to `LIVE_UML_FULL_MAX`, default 120 classes) are drawn
  whole. Larger ones are drawn as the neighbourhood of the classes the last
  *N* commits touched, with their superclass chains up to BFO.
- Classes from the newest commit are outlined in red, the rest of the window
  in amber. Click a class for the OWL it was drawn from; click a class name in
  the commit list to jump to it.
- Needs Graphviz (`dot`) on the server for the proper layout (falls back to
  owl2uml's built-in layout). `OWL2UML_URL` sends drawings to a running
  owl2uml service instead of rendering in-process.

Try it without an API key: start the server, open `/uml`, then run
`python scripts/live_uml_demo.py`, which commits a dozen hand-written
proposals (a small contract-law fragment) through the real gate.

| Variable | Default | Meaning |
|---|---|---|
| `LIVE_UML_FULL_MAX` | 120 | draw the whole ontology up to this many classes |
| `LIVE_UML_FOCUS_MAX` | 90 | cap on classes in the recent-commits view |
| `LIVE_UML_MIN_INTERVAL_S` | 2 | at most one redraw per ontology this often |
| `LIVE_UML_ASPECT_MAX` | 60 | fit the layout to the window up to this many classes |
| `OWL2UML_SRC` | `vendor/owl2uml/src` | use another owl2uml checkout |
| `OWL2UML_URL` | (empty) | render remotely via an owl2uml web service |

## Related work

The closest prior systems are OntoGPT and its SPIRES engine, which use an
LLM to extract schema-conformant instances from text and ground them to
ontology terms. BFO-Agent differs in what governs admission: rather than
grounding extracted assertions to existing terms, it gates every commit on
a description-logic reasoner, admitting a claim only if it leaves the graph
consistent and coherent under BFO.

## License

Code: Apache 2.0
Ontology artifact: CC-BY 4.0
