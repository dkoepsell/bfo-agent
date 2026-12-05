"""Live UML view of an ontology while BFO-Agent builds it.

The drawing is made by OWL -> UML (owl2uml, github.com/dkoepsell/OWLtoUML),
vendored under ``vendor/owl2uml`` (or taken from ``OWL2UML_SRC``). This module
is the bridge between the two:

* **snapshot**: the in-memory working ontology is serialized as N-Triples
  under the orchestrator lock (tens of milliseconds even for SOoL), so the
  view shows commits the moment they land, including amortized-save mode
  where the file on disk lags behind memory.
* **focus**: a large ontology is drawn as the neighbourhood of the classes
  the most recent commits touched, plus their superclass chains up to BFO.
  Small ontologies are drawn whole (``mode=auto``).
* **render**: owl2uml's own pipeline (parse -> postprocess with the BFO
  profile -> Graphviz), so the picture is the one owltouml.davidkoepsell.com
  would draw for the same triples.
* **stream**: a Server-Sent Events feed that announces every new revision;
  the browser then fetches the drawing for it.

Nothing here runs on the feed's hot path. The only hook in the pipeline is a
revision counter and a short ring buffer of touched classes, which
``OntologyManager.commit_proposal`` keeps for this module to read.

Optionally, ``OWL2UML_URL`` sends the drawing to a running owl2uml web
service (``/api/render``) instead of rendering in-process.
"""
from __future__ import annotations

import functools
import io
import json
import logging
import os
import re
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Callable, Iterable, Optional

from flask import Response, jsonify, request

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent

# ----- configuration (environment) -------------------------------------------
OWL2UML_SRC = Path(os.getenv("OWL2UML_SRC", str(ROOT / "vendor" / "owl2uml" / "src")))
OWL2UML_URL = os.getenv("OWL2UML_URL", "").strip().rstrip("/")
# auto mode draws the whole ontology up to this many named classes, then
# switches to the focus view.
FULL_MAX_CLASSES = int(os.getenv("LIVE_UML_FULL_MAX", "120"))
# the focus view stops adding neighbours past this many drawn classes.
FOCUS_MAX_CLASSES = int(os.getenv("LIVE_UML_FOCUS_MAX", "90"))
# at most one new drawing per ontology per this many seconds.
MIN_INTERVAL_S = float(os.getenv("LIVE_UML_MIN_INTERVAL_S", "2"))
# how long a snapshot may wait for the feed to release the lock.
LOCK_WAIT_S = float(os.getenv("LIVE_UML_LOCK_WAIT_S", "20"))

_RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
_RDFS = "http://www.w3.org/2000/01/rdf-schema#"
_OWL = "http://www.w3.org/2002/07/owl#"


def _owl2uml():
    """Import owl2uml from the vendored copy (or OWL2UML_SRC)."""
    if str(OWL2UML_SRC) not in sys.path and OWL2UML_SRC.is_dir():
        sys.path.insert(0, str(OWL2UML_SRC))
    import owl2uml  # noqa: F401  (raises ImportError if neither is present)
    return owl2uml


def available() -> dict:
    """What the live view can use on this host."""
    out = {"owl2uml": False, "graphviz": False, "remote": OWL2UML_URL or None,
           "source": str(OWL2UML_SRC)}
    try:
        _owl2uml()
        from owl2uml.dot import dot_available
        out["owl2uml"] = True
        out["graphviz"] = bool(dot_available())
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)
    return out


# ----- snapshot ----------------------------------------------------------------

def snapshot(mgr, lock: threading.Lock) -> tuple[int, bytes, list[dict]]:
    """(revision, N-Triples bytes, recent commits) of the in-memory ontology.

    Taken under the orchestrator lock so a half-applied proposal is never
    drawn. Raises TimeoutError if the feed holds the lock past LOCK_WAIT_S."""
    if not lock.acquire(timeout=LOCK_WAIT_S):
        raise TimeoutError("the feed is holding the ontology; try again shortly")
    try:
        rev = getattr(mgr, "revision", 0)
        buf = io.BytesIO()
        mgr.working.save(file=buf, format="ntriples")
        recent = list(getattr(mgr, "recent_touched", []) or [])
    finally:
        lock.release()
    return rev, buf.getvalue(), recent


# ----- graph helpers -------------------------------------------------------------

_BAD_IRI = re.compile(r'[\s<>"{}|\\^`]')
# <...> terms in an N-Triples line, allowing the spaces a malformed IRI holds
_IRI_TERM = re.compile(rb"<([^<>]*)>")


def parse_snapshot(data: bytes):
    """N-Triples -> rdflib Graph, dropping triples whose IRIs are malformed
    (owlready2 will store an IRI with a space in it; Turtle cannot write one,
    and owl2uml's source panel serializes Turtle)."""
    from rdflib import Graph
    keep, dropped = [], 0
    for line in data.split(b"\n"):
        # an IRI term is <...> outside a literal; owlready2 writes literals
        # after the predicate, so checking the bracketed terms is enough
        iris = _IRI_TERM.findall(line.split(b'"', 1)[0])
        if any(_BAD_IRI.search(i.decode("utf-8", "replace")) for i in iris):
            dropped += 1
            continue
        keep.append(line)
    if dropped:
        log.info("live_uml: dropped %d triple(s) with malformed IRIs", dropped)
    g = Graph()
    g.parse(data=b"\n".join(keep), format="nt")
    g.dropped_triples = dropped  # type: ignore[attr-defined]
    return g


def local_name(iri: str) -> str:
    return re.split(r"[#/]", str(iri))[-1]


def _closure(g, node, out, seen) -> None:
    """Copy node's triples and, through blank nodes, everything they hang on
    (restrictions, unions, RDF lists)."""
    from rdflib import BNode
    if node in seen:
        return
    seen.add(node)
    for p, o in g.predicate_objects(node):
        out.add((node, p, o))
        if isinstance(o, BNode):
            _closure(g, o, out, seen)


def _named_objects(g, node) -> set:
    """Named IRIs node's description refers to (through blank nodes too)."""
    from rdflib import BNode, Graph, URIRef
    tmp = Graph()
    _closure(g, node, tmp, set())
    names = set()
    for _s, p, o in tmp:
        if isinstance(o, URIRef) and not str(o).startswith((_RDF, _RDFS, _OWL)):
            names.add(o)
        if isinstance(p, URIRef) and not str(p).startswith((_RDF, _RDFS, _OWL)):
            names.add(p)
    return names


def named_class_count(g) -> int:
    from rdflib import OWL, RDF, URIRef
    return sum(1 for s in set(g.subjects(RDF.type, OWL.Class)) if isinstance(s, URIRef))


def resolve_frags(g, frags: Iterable[str]) -> set:
    """Fragments (as proposal_touched_iris returns them) -> IRIs in g."""
    from rdflib import URIRef
    want = {f for f in frags if f}
    if not want:
        return set()
    hits = set()
    for s in set(g.subjects()):
        if isinstance(s, URIRef) and local_name(s) in want:
            hits.add(s)
    return hits


def focus_subgraph(g, seeds: set, neighbours: int = 1, max_classes: int = FOCUS_MAX_CLASSES,
                   children_per_node: int = 8):
    """The part of g a reader needs to see the seeds in context.

    * seeds, and neighbours (named things they refer to, and up to
      ``children_per_node`` of their subclasses) out to ``neighbours`` hops,
      with their full descriptions;
    * every class those descriptions mention, declared and labelled;
    * the superclass chain of all of the above up to BFO.
    """
    from rdflib import Graph, OWL, RDF, RDFS, URIRef
    out = Graph()
    for prefix, ns in g.namespaces():
        out.bind(prefix, ns, override=True)
    for o in g.subjects(RDF.type, OWL.Ontology):
        out.add((o, RDF.type, OWL.Ontology))      # no owl:imports: never fetch BFO

    core = set(seeds)
    frontier = set(seeds)
    for _ in range(max(0, neighbours)):
        nxt = set()
        for n in frontier:
            nxt |= {x for x in _named_objects(g, n) if (x, RDF.type, OWL.Class) in g
                    or (x, RDF.type, OWL.NamedIndividual) in g}
            kids = [c for c in g.subjects(RDFS.subClassOf, n) if isinstance(c, URIRef)]
            nxt |= set(sorted(kids, key=str)[:children_per_node])
        nxt -= core
        room = max_classes - len(core)
        if room <= 0:
            break
        nxt = set(sorted(nxt, key=str)[:room])
        core |= nxt
        frontier = nxt
        if not frontier:
            break

    def declare(x):
        for t in g.objects(x, RDF.type):
            out.add((x, RDF.type, t))
        for p in (RDFS.label, RDFS.comment, OWL.inverseOf):
            for o in g.objects(x, p):
                out.add((x, p, o))

    for n in core:
        _closure(g, n, out, set())

    mentioned = set()
    for n in core:
        mentioned |= _named_objects(g, n)
    for x in mentioned:
        declare(x)

    # superclass chains (named parents only) up to the top
    todo = [x for x in core | mentioned if (x, RDF.type, OWL.Class) in g]
    seen = set()
    while todo:
        c = todo.pop()
        if c in seen:
            continue
        seen.add(c)
        declare(c)
        for parent in g.objects(c, RDFS.subClassOf):
            if isinstance(parent, URIRef):
                out.add((c, RDFS.subClassOf, parent))
                declare(parent)
                if (parent, RDF.type, OWL.Class) not in out:
                    out.add((parent, RDF.type, OWL.Class))
                todo.append(parent)
    return out, core


@functools.lru_cache(maxsize=4)
def _import_labels(path: str, mtime: float) -> dict:
    """rdfs:label of every term in the imported upper ontology (BFO)."""
    from rdflib import Graph, RDFS, URIRef
    g = Graph()
    g.parse(path)
    out = {}
    for s_, o in g.subject_objects(RDFS.label):
        if isinstance(s_, URIRef) and (s_ not in out or getattr(o, "language", None) == "en"):
            out[s_] = o
    return out


def add_import_labels(g, bfo_path) -> int:
    """Label the BFO/RO terms g uses but does not label itself (the working
    graph imports BFO, so without this its properties draw as BFO_0000057)."""
    from rdflib import RDFS, URIRef
    p = Path(bfo_path)
    if not p.exists():
        return 0
    labels = _import_labels(str(p), p.stat().st_mtime)
    used = {x for t in g for x in t if isinstance(x, URIRef) and x in labels}
    n = 0
    for x in used:
        if (x, RDFS.label, None) not in g:
            g.add((x, RDFS.label, labels[x]))
            n += 1
    return n


# ----- rendering -------------------------------------------------------------------

# owl2uml's aspect fitting runs Graphviz several times; worth it only while
# the drawing is small.
ASPECT_MAX_CLASSES = int(os.getenv("LIVE_UML_ASPECT_MAX", "60"))


def _render_local(graph, name: str, aspect: float | None = None) -> dict:
    o2u = _owl2uml()  # noqa: F841
    from rdflib import Graph
    from owl2uml.load import Loaded, annotate_model
    from owl2uml.parse import parse_ontology
    from owl2uml.postprocess import postprocess
    from owl2uml.profiles import available as profiles, load as load_profile
    from owl2uml.dot import dot_available, render_dot_svg
    from owl2uml.layout import layout
    from owl2uml.render import render_svg

    loaded = Loaded(graph=graph, imported=Graph(), source=name, syntax="N-Triples",
                    loader="owlready2 (bfo-agent, in memory)")
    model = parse_ontology(name, graph=graph)
    annotate_model(model, loaded)
    prof = load_profile("bfo", graph) if "bfo" in profiles() else None
    report = postprocess(model, prune=True, profile=prof, graph=graph)
    source = None
    if dot_available():
        try:
            from owl2uml.source import build_source
            source = build_source(graph, model)
        except Exception:  # noqa: BLE001 - the drawing matters more
            source = None
        fit = aspect if aspect and len(model.classes) <= ASPECT_MAX_CLASSES else None
        svg = render_dot_svg(model, source=source, screen=True, aspect=fit)
        engine = "graphviz"
    else:
        w, h = layout(model)
        svg = render_svg(model, w, h)
        engine = "builtin"
    nodes = {cid: f"n{i}" for i, cid in enumerate(model.classes)}
    return {"svg": svg, "engine": engine, "classes": len(model.classes),
            "edges": len(model.edges), "pruned": report.get("pruned", 0), "nodes": nodes}


def _render_remote(graph, name: str) -> dict:
    import requests
    data = graph.serialize(format="turtle").encode("utf-8")
    r = requests.post(f"{OWL2UML_URL}/api/render",
                      files={"file": (name + ".ttl", data, "text/turtle")},
                      data={"profile": "bfo", "imports": "none", "aspect": "1.6"},
                      timeout=120)
    body = r.json()
    if r.status_code != 200:
        raise RuntimeError(body.get("error") or f"owl2uml service: HTTP {r.status_code}")
    return {"svg": body["svg"], "engine": f"remote {body.get('engine', '')}".strip(),
            "classes": body.get("classes"), "edges": body.get("edges"),
            "pruned": body.get("pruned", 0), "nodes": {}}


def render(nt: bytes, recent: list[dict], *, mode: str = "auto", recent_n: int = 15,
           neighbours: int = 1, name: str = "working", bfo_path=None,
           aspect: float | None = None) -> dict:
    """Draw a snapshot. ``mode``: auto | full | focus."""
    t0 = time.monotonic()
    g = parse_snapshot(nt)
    total = named_class_count(g)
    window = recent[-recent_n:] if recent_n > 0 else []
    frag_rev: dict[str, int] = {}
    for c in window:
        for f in c.get("frags") or []:
            frag_rev[f] = c["revision"]
    chosen = mode
    if mode == "auto":
        chosen = ("full" if total <= FULL_MAX_CLASSES
                  else "focus" if frag_rev else "empty")
    if chosen == "focus" and not frag_rev:
        chosen = "empty"

    if chosen == "empty":
        return {"svg": None, "mode": chosen, "total_classes": total, "classes": 0,
                "edges": 0, "focus": [], "engine": None,
                "message": (f"{total} classes, and no commits yet in this session. "
                            "The drawing starts with the next commit; choose "
                            "\"whole ontology\" to draw all of it now.")}
    focus_iris = resolve_frags(g, frag_rev)
    draw = g
    if chosen == "focus":
        draw, _core = focus_subgraph(g, focus_iris, neighbours=neighbours)
    if bfo_path:
        add_import_labels(draw, bfo_path)

    out = _render_remote(draw, name) if OWL2UML_URL else _render_local(draw, name, aspect)
    nodes = out.pop("nodes", {})
    focus = []
    for iri in sorted(focus_iris, key=str):
        focus.append({"iri": str(iri), "label": local_name(iri),
                      "revision": frag_rev.get(local_name(iri)),
                      "node": nodes.get(str(iri))})
    out.update({"mode": chosen, "total_classes": total, "focus": focus,
                "render_ms": int((time.monotonic() - t0) * 1000)})
    return out


# ----- cache and throttling ------------------------------------------------------------

class _Cache:
    """Last few drawings per (ontology, revision, view); one render at a time
    per ontology so several open viewers never stampede Graphviz."""

    def __init__(self, size: int = 12):
        self.size = size
        self.items: OrderedDict = OrderedDict()
        self.locks: dict[str, threading.Lock] = {}
        self.last: dict[str, dict] = {}   # newest drawing per ontology+view
        self.guard = threading.Lock()

    def lock_for(self, name: str) -> threading.Lock:
        with self.guard:
            return self.locks.setdefault(name, threading.Lock())

    def get(self, key):
        with self.guard:
            v = self.items.get(key)
            if v is not None:
                self.items.move_to_end(key)
            return v

    def put(self, key, value):
        with self.guard:
            self.items[key] = value
            self.items.move_to_end(key)
            while len(self.items) > self.size:
                self.items.popitem(last=False)
            self.last[key[0] + "|" + key[2]] = value


_cache = _Cache()


def drawing(mgr, name: str, lock: threading.Lock, *, mode: str, recent_n: int,
            neighbours: int, aspect: float | None = None) -> dict:
    view = f"{mode}:{recent_n}:{neighbours}:{aspect or ''}"
    rev = getattr(mgr, "revision", 0)
    hit = _cache.get((name, rev, view))
    if hit is not None:
        return hit
    with _cache.lock_for(name):
        hit = _cache.get((name, getattr(mgr, "revision", 0), view))
        if hit is not None:
            return hit
        prev = _cache.last.get(name + "|" + view)
        if prev:
            wait = MIN_INTERVAL_S - (time.time() - prev["at"])
            if wait > 0:
                time.sleep(wait)   # coalesce bursts of commits into one drawing
        rev, nt, recent = snapshot(mgr, lock)
        out = render(nt, recent, mode=mode, recent_n=recent_n,
                     neighbours=neighbours, name=name,
                     bfo_path=getattr(mgr, "bfo_path", None), aspect=aspect)
        latest = recent[-1] if recent else None
        out.update({"ontology": name, "revision": rev, "at": time.time(),
                    "latest_commit": latest, "commits_seen": len(recent)})
        _cache.put((name, rev, view), out)
        return out


# ----- Flask routes ----------------------------------------------------------------------

def register(app, resolve: Callable, lock: threading.Lock) -> None:
    """``resolve(name_or_None) -> (manager, resolved_name)``, raising KeyError
    for an unknown ontology (the orchestrator's _resolve_ontology_for_read)."""

    def _args():
        mode = request.args.get("mode", "auto")
        mode = mode if mode in ("auto", "full", "focus") else "auto"
        try:
            recent_n = max(1, min(200, int(request.args.get("recent", 15))))
        except ValueError:
            recent_n = 15
        try:
            neighbours = max(0, min(3, int(request.args.get("neighbours", 1))))
        except ValueError:
            neighbours = 1
        try:
            # the viewer's width/height, rounded so resizes don't defeat the cache
            aspect = round(max(0.5, min(3.0, float(request.args["aspect"]))), 1)
        except (KeyError, ValueError):
            aspect = None
        return mode, recent_n, neighbours, aspect

    def _get(name):
        mgr, resolved = resolve(name)
        mode, recent_n, neighbours, aspect = _args()
        return drawing(mgr, resolved, lock, mode=mode, recent_n=recent_n,
                       neighbours=neighbours, aspect=aspect)

    @app.get("/uml")
    def live_uml_page():
        from flask import send_from_directory
        return send_from_directory(app.static_folder, "uml.html")

    @app.get("/graph/uml/status")
    def live_uml_status():
        return jsonify(available())

    @app.get("/graph/uml")
    def live_uml_json():
        try:
            out = _get(request.args.get("ontology"))
        except KeyError:
            return jsonify({"error": "no such ontology"}), 404
        except TimeoutError as e:
            return jsonify({"error": str(e), "busy": True}), 503
        except ImportError as e:
            return jsonify({"error": f"owl2uml is not available: {e}"}), 501
        except Exception as e:  # noqa: BLE001
            log.exception("live uml render failed")
            return jsonify({"error": f"render failed: {e}"}), 500
        return jsonify(out)

    @app.get("/graph/uml.svg")
    def live_uml_svg():
        try:
            out = _get(request.args.get("ontology"))
        except KeyError:
            return jsonify({"error": "no such ontology"}), 404
        except Exception as e:  # noqa: BLE001
            return jsonify({"error": str(e)}), 500
        if not out.get("svg"):
            return jsonify({"error": out.get("message", "nothing to draw")}), 409
        resp = Response(out["svg"], mimetype="image/svg+xml")
        resp.headers["X-Revision"] = str(out["revision"])
        return resp

    @app.get("/graph/uml/stream")
    def live_uml_stream():
        """SSE: one ``revision`` event per change to the ontology (at most one
        per MIN_INTERVAL_S), carrying the commits since the last event. The
        browser fetches /graph/uml for the drawing. With no ?ontology= the
        stream follows whichever ontology is active, and says when that
        changes."""
        name = request.args.get("ontology")
        try:
            resolve(name)
        except KeyError:
            return jsonify({"error": "no such ontology"}), 404

        def sse(event: str, obj) -> str:
            return f"event: {event}\ndata: {json.dumps(obj)}\n\n"

        def gen():
            last_rev, last_name, last_emit, last_beat = None, None, 0.0, time.monotonic()
            try:
                while True:
                    try:
                        mgr, resolved = resolve(name)
                    except KeyError:
                        yield sse("gone", {"ontology": name})
                        return
                    rev = getattr(mgr, "revision", 0)
                    now = time.monotonic()
                    if resolved != last_name:
                        yield sse("ontology", {"ontology": resolved, "revision": rev})
                        last_name, last_rev, last_emit = resolved, rev, now
                        last_beat = now
                    elif rev != last_rev and now - last_emit >= MIN_INTERVAL_S:
                        since = [c for c in list(getattr(mgr, "recent_touched", []))
                                 if last_rev is None or c["revision"] > last_rev]
                        yield sse("revision", {"ontology": resolved, "revision": rev,
                                               "commits": since[-20:]})
                        last_rev, last_emit, last_beat = rev, now, now
                    elif now - last_beat >= 15:
                        yield ": ping\n\n"
                        last_beat = now
                    time.sleep(0.4)
            except GeneratorExit:
                return

        return Response(gen(), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                                 "Connection": "keep-alive"})
