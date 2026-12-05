# owl2uml (vendored)

`src/owl2uml/` is a verbatim copy of the `owl2uml` package from
[dkoepsell/OWLtoUML](https://github.com/dkoepsell/OWLtoUML), the engine behind
owltouml.davidkoepsell.com. BFO-Agent's live UML view (`app/live_uml.py`,
`client/uml.html`) draws the ontology with it.

- Upstream commit: `873740a135e68a3edb53b7da5918a869f7a29901` (2026-11-25)
- Copied: `src/owl2uml/` only (no web app, tests, Java helpers' build output)
- Local changes: none

To update, run `scripts/sync_owl2uml.sh [path-to-OWLtoUML-checkout]`, or point
`OWL2UML_SRC` at a checkout's `src/` directory to use it without copying.

Runtime needs: `rdflib`, `networkx`, `pyyaml` (in `requirements.txt`) and,
for the proper layout, Graphviz `dot` on PATH. Without Graphviz owl2uml falls
back to its built-in layout. owl2uml also looks for Graphviz in
`vendor/owl2uml/.local/` (what OWLtoUML's `scripts/setup.sh` installs, when
copied here), for hosts where Graphviz cannot be installed system-wide.
