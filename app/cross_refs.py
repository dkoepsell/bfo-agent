"""Internal cross-references as designators (SPEC-extraction-precision 4.4).

A citation inside a source ("§ 107.5(a)", "Article 6(1)", "see Section 3",
"(Smith 2019, p. 4)") is a designator (LOF ODP-001): an information entity
that denotes the unit it cites. A designator whose unit is absent from the
source, or present only as "[Reserved]" / repealed text (ODP-005), is
dangling, and is reported as evidence -- never silently retargeted.

Pure functions (:func:`extract`, :func:`audit`) plus a sidecar inventory
(``cross_references.json`` next to ``working.owl``) and the write path for
designator individuals (:func:`record_designators`).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

# "§ 107.5(a)", "§§ 107.31 and 107.33", "section 107.160(d)(2)(ii)"
_SUBDIV = r"(?P<sub>(?:\([0-9a-zA-Z]{1,4}\))*)"
_SECTION_CITE = re.compile(
    r"(?:§+\s*|\b(?:section|sec\.)\s+)(?P<num>\d+(?:\.\d+)?[a-z]?)" + _SUBDIV, re.I)
_ARTICLE_CITE = re.compile(r"\b(?:Article|Art\.)\s+(?P<num>\d+[a-z]?)" + _SUBDIV, re.I)
_RULE_CITE = re.compile(r"\bRule\s+(?P<num>\d+[a-z]?)" + _SUBDIV)
_CHAPTER_CITE = re.compile(r"\bChapter\s+(?P<num>\d+|[IVXLC]+)\b")
_PROP_CITE = re.compile(r"\b(?P<num>[IV]+(?:P|D|A|Def\.?|Ax\.?)\d+)\b")   # Spinoza: "IP8", "ID3"
# "(Smith 2019, p. 4)", "(Smith and Jones 2019)", "Smith et al. (2019)"
_AUTHOR_YEAR = re.compile(
    r"\((?P<who>[A-Z][A-Za-z'\-]+(?:\s+(?:and|&)\s+[A-Z][A-Za-z'\-]+|\s+et al\.)?),?\s+"
    r"(?P<year>(?:1[6-9]|20)\d{2}[a-z]?)(?:,\s*(?:p|pp)\.\s*(?P<page>[\d\-–]+))?\)"
    r"|(?P<who2>[A-Z][A-Za-z'\-]+(?:\s+et al\.)?)\s+\((?P<year2>(?:1[6-9]|20)\d{2}[a-z]?)\)")

_DEAD = re.compile(r"\[\s*(?:reserved|removed)\s*\]|\breserved\b\s*\.?\s*$|\b(?:repealed|removed and reserved)\b",
                   re.I)


def extract(text: str) -> list[dict]:
    """Every internal citation in ``text``: ``{text, kind, target, sub, start}``.

    ``target`` is the structural locator of the cited unit in the
    ``legal_source`` convention ("sec_107.5", "art_6", "rule_12"), or for
    author-year citations a bibliographic key ("smith_2019"). ``sub`` keeps
    the subdivision ("(a)", "(d)(2)(ii)")."""
    out: list[dict] = []
    seen: set[tuple[int, str]] = set()
    text = text or ""
    for rx, kind, prefix in ((_SECTION_CITE, "section", "sec_"), (_ARTICLE_CITE, "article", "art_"),
                             (_RULE_CITE, "rule", "rule_"), (_CHAPTER_CITE, "chapter", "chap_"),
                             (_PROP_CITE, "proposition", "prop_")):
        for m in rx.finditer(text):
            key = (m.start(), kind)
            if key in seen:
                continue
            seen.add(key)
            out.append({"text": m.group(0).strip(), "kind": kind,
                        "target": prefix + m.group("num"),
                        "sub": (m.groupdict().get("sub") or ""), "start": m.start()})
    for m in _AUTHOR_YEAR.finditer(text):
        who = m.group("who") or m.group("who2") or ""
        year = m.group("year") or m.group("year2") or ""
        surname = re.split(r"\s+", who.strip())[0].lower()
        out.append({"text": m.group(0).strip(), "kind": "author-year",
                    "target": f"{surname}_{year}", "sub": m.group("page") or "",
                    "start": m.start()})
    out.sort(key=lambda c: c["start"])
    return out


def _base(locator: str) -> str:
    return (locator or "").split("/", 1)[0]


def inventory(units) -> dict[str, str]:
    """``{base locator: status}`` for a source's units: 'live', 'reserved'
    or 'repealed'. ``units`` are ``legal_source.SourceUnit``-like objects
    (``.locator``, ``.text``) or dicts with those keys."""
    inv: dict[str, str] = {}
    for u in units or ():
        loc = getattr(u, "locator", None) or (u.get("locator") if isinstance(u, dict) else None)
        txt = getattr(u, "text", None) or (u.get("text") if isinstance(u, dict) else "") or ""
        if not loc:
            continue
        base = _base(loc)
        head = txt.strip()[:160]
        status = "live"
        if _DEAD.search(head):
            status = "repealed" if re.search(r"repealed", head, re.I) else "reserved"
        # a unit with any live text keeps the base live
        if inv.get(base) == "live":
            continue
        inv[base] = status if base not in inv or status == "live" else inv[base]
    return inv


def status_of(citation: dict, inv: dict[str, str]) -> str:
    """'resolved', 'absent', 'reserved', 'repealed', or 'external' (an
    author-year citation, or a unit kind the source has no units of)."""
    if citation["kind"] == "author-year":
        return "external"
    tgt = citation["target"]
    if tgt in inv:
        return "resolved" if inv[tgt] == "live" else inv[tgt]
    prefix = tgt.split("_", 1)[0] + "_"
    if not any(k.startswith(prefix) for k in inv):
        return "external"
    return "absent"


def audit(units) -> dict:
    """Cross-reference audit of a whole source: every citation in every unit
    with its status; ``dangling`` lists those whose cited unit is absent,
    reserved or repealed."""
    units = list(units or ())
    inv = inventory(units)
    cites = []
    for u in units:
        loc = getattr(u, "locator", None) or (u.get("locator") if isinstance(u, dict) else "")
        txt = getattr(u, "text", None) or (u.get("text") if isinstance(u, dict) else "") or ""
        for c in extract(txt):
            if c["kind"] in ("section", "article", "rule") and c["target"] == _base(loc or ""):
                continue    # a heading naming its own unit is not a citation
            c = dict(c, cited_from=loc, status=status_of(c, inv))
            c.pop("start", None)
            cites.append(c)
    dangling = [c for c in cites if c["status"] in ("absent", "reserved", "repealed")]
    return {"inventory": inv, "citations": cites, "dangling": dangling}


# ------------------------------------------------------------ sidecar

SIDECAR = "cross_references.json"


def save_inventory(working_path, act_id: str, inv: dict[str, str]) -> None:
    p = Path(working_path).resolve().parent / SIDECAR
    try:
        data = json.loads(p.read_text()) if p.exists() else {}
    except Exception:
        data = {}
    data[act_id or "unscoped"] = inv
    p.write_text(json.dumps(data, indent=1, sort_keys=True))


def load_inventory(working_path, act_id: str) -> dict[str, str] | None:
    p = Path(working_path).resolve().parent / SIDECAR
    try:
        return (json.loads(p.read_text()) or {}).get(act_id or "unscoped") if p.exists() else None
    except Exception:
        return None


# ------------------------------------------------------------ write path

def record_designators(mgr, claim: dict) -> list[dict]:
    """Mint one designator individual per internal citation in the claim's
    verbatim quote, each annotated with the unit it denotes and, when the
    act's unit inventory is known, its status. Returns the citations with
    status (dangling ones are what the caller reports). Annotations only:
    nothing here changes what the reasoner entails."""
    from . import legal_kernel as lk

    quote = claim.get("source_quote") or ""
    cites = [c for c in extract(quote) if c["kind"] != "author-year" or quote]
    if not cites:
        return []
    act_id = claim.get("act_id") or ""
    inv = load_inventory(mgr.working_path, act_id)
    # LOF ODP-001 legal designator. The vendored LOF base files do not
    # declare it yet, so it is declared here on first use.
    designator = lk.LOF_NS + "ODP001_0001007"
    if not lk._objects(mgr, designator, lk.RDF_TYPE):
        lk._put(mgr, designator, lk.RDF_TYPE, lk.OWL_CLASS)
        lk._put(mgr, designator, lk.RDFS_SUBCLASS, "http://purl.obolibrary.org/obo/BFO_0000031")
        lk._put(mgr, designator, lk.RDFS_LABEL, lk._lit("legal designator", "en"))
        lk._put(mgr, designator, lk.IAO_DEFINITION,
                lk._lit("A generically dependent continuant that denotes a unit of a source "
                        "(a section, article, rule, proposition or work) by citing it "
                        "(LOF ODP-001).", "en"))
    out = []
    loc = claim.get("locator") or "unknown"
    for c in cites:
        status = status_of(c, inv) if inv else "unknown"
        iri = lk._working(f"Cite_{lk._slug(act_id or 'unscoped')}_{lk._slug(loc)}_"
                          f"{lk._slug(c['target'] + c['sub'])}")
        lk._put(mgr, iri, lk.RDF_TYPE, lk.OWL_INDIVIDUAL)
        lk._put(mgr, iri, lk.RDF_TYPE, designator)
        lk._put(mgr, iri, lk.RDFS_LABEL, lk._lit(f"citation '{c['text']}' in {loc}", "en"))
        lk._put(mgr, iri, lk._working_meta("denotesUnit"), lk._lit(c["target"] + c["sub"]))
        lk._put(mgr, iri, lk._working_meta("sourceLocator"), lk._lit(loc))
        if status != "unknown":
            lk._remove(mgr, iri, lk._working_meta("citationStatus"), None)
            lk._put(mgr, iri, lk._working_meta("citationStatus"), lk._lit(status))
        d = claim.get("designation")
        if d and d.get("term"):
            # 4b: "the term X is defined in § N" -- X's meaning is the cited
            # provision's, so the designator names the term it carries.
            lk._put(mgr, iri, lk._working_meta("designatesTerm"), lk._lit(d["term"]))
        out.append(dict(c, status=status, cited_from=loc))
    return out
