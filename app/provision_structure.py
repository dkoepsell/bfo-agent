"""Provision structure for extracted claims (any genre).

The extractor emits atomic claims, one per quote. Enumerated text breaks
that: a lead-in ("... must meet one of the following:", "unless the aircraft:",
"Civil twilight means the following:") governs items that are not
commitments on their own. This module repairs the claim list after
extraction, from the passage itself:

* alternatives -> ONE claim whose content is the disjunction (rule 24 /
  spec 4.7): "one of the following", "either ... or", "any of the
  following", items ending "; or";
* exceptions, conditions and purposes -> attached to the parent norm
  (rule 25): "unless", "except", "if", "provided that", "in order to";
* enumerated definitions -> ONE definition over the union of its limbs (4a);
* "the term X is defined in § N" -> a designation, not a definition (4b);
* a quote that is only a lead-in and lacks the claim's own words ->
  needs_review (4c);
* repeated quotes are placed at the occurrence nearest the reading cursor,
  not the first match (4.8);
* coverage gaps: units of the source no claim falls under (6).

Pure functions over dicts and strings; no model calls.
"""
from __future__ import annotations

import re

from . import legal_source as ls

ALT_MARKER = re.compile(r"\b(?:one of the following|any of the following|at least one of the following|"
                        r"either\b|one or more of the following|is grounds? for)", re.I)
EXCEPTION_MARKER = re.compile(r"\b(?:unless|except(?: that| when| for| as)?|provided that|if|where|"
                              r"in the case of|other than)\b", re.I)
PURPOSE_MARKER = re.compile(r"\b(?:in order to|so as to|for the purpose of|to ensure that)\b", re.I)
DEFINES_MARKER = re.compile(r"\b(?:means|shall mean|is defined as|refers to)\b", re.I)
ENUM = re.compile(r"^\s*\((?:\d{1,3}|[a-z]{1,4}|[A-Z]{1,3})\)\s+")
# A predicate with no subject: the limb of an enumerated condition.
_FRAGMENT_START = re.compile(
    r"^\s*(?:\((?:\d{1,3}|[a-z]{1,4}|[A-Z]{1,3})\)\s+)?"
    r"(?:(?:Is|Are|Was|Were|Does|Do|Did|Has|Have|Had|Holds|Completes|Passes|Meets|Remains|"
    r"Operates|Flies|Uses|Includes|Contains|Consists|Results|Occurs|Must|May|Shall|Will|Can|Not|"
    r"Unless|Except|If|Provided|Where|When|While|In order to|So as to|To)\b|[a-z])")
_DEFINED_IN = re.compile(
    r"^\W*(?:the term\s+)?[\"'“‘]?(?P<term>[^\"'”’]{2,80}?)[\"'”’]?\s+"
    r"(?:is|are|has the meaning)\s+(?:as\s+)?(?:defined|given|set out|set forth)\s+in\s+"
    r"(?P<cite>.{2,80}?)\s*(?:[.;]\s*$|;|\.\s+[A-Z]|$)",
    re.I)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _stem(s: str) -> str:
    return " ".join(re.sub(r"(?<=[a-z]{3})(?:es|s)$", "", w) for w in _norm(s).split())


def is_fragment(quote: str) -> bool:
    """A quote that starts with an enumerator, a subject-less predicate or a
    connective: it cannot stand as a norm on its own."""
    return bool(_FRAGMENT_START.match(quote or ""))


# ------------------------------------------------------------ placement

def occurrences(quote: str, passage: str) -> list[tuple[int, int]]:
    """Every (start, end) of ``quote`` in ``passage`` under the verbatim
    normalisation (whitespace/typography)."""
    q = ls.normalize(quote)
    if not q:
        return []
    t, idx = ls._normalize_with_map(passage or "")
    out, i = [], t.find(q)
    while i >= 0:
        out.append((idx[i], idx[i + len(q) - 1] + 1))
        i = t.find(q, i + 1)
    return out


def place(quote: str, passage: str, cursor: int = 0) -> tuple[int, int] | None:
    """The occurrence of ``quote`` to credit: the first at or after
    ``cursor`` (claims come in reading order), else the nearest before it.
    Spec 4.8: never simply the first match in the passage."""
    occ = occurrences(quote, passage)
    if not occ:
        return None
    after = [o for o in occ if o[0] >= cursor]
    return after[0] if after else min(occ, key=lambda o: abs(o[0] - cursor))


def unit_at(offset: int, units) -> object | None:
    """The unit whose offsets contain ``offset`` (else the last unit that
    starts before it)."""
    best = None
    for u in units:
        s, e = u.offsets
        if s <= offset < e:
            return u
        if s <= offset:
            best = u
    return best


# ------------------------------------------------------------ lead-ins

def _line_bounds(passage: str, pos: int) -> tuple[int, int]:
    s = passage.rfind("\n", 0, pos) + 1
    e = passage.find("\n", pos)
    return s, (len(passage) if e < 0 else e)


def lead_in(passage: str, start: int) -> tuple[int, int] | None:
    """The span of the lead-in governing the enumerated item that contains
    ``start``: the nearest line above ending in ":" (or in "unless"/"if"
    phrasing followed by ":"), within the same section. None when ``start``
    is not inside an enumerated item or no lead-in is found. A lead-in that
    is itself an enumerated item ("(b) ... unless the aircraft:") counts."""
    ls_, le = _line_bounds(passage, start)
    line = passage[ls_:le]
    in_item = bool(ENUM.match(line)) or is_fragment(passage[start:le])
    # a lead-in on the same line before the quote ("... unless the aircraft: (1) Is")
    same = passage[ls_:start]
    if ":" in same and same.rstrip().endswith(":"):
        return ls_, ls_ + len(same.rstrip())
    if not in_item:
        return None
    pos = ls_ - 1
    seen_items = 0
    while pos > 0:
        ps, pe = _line_bounds(passage, pos - 1 if passage[pos] == "\n" else pos)
        prev = passage[ps:pe].strip()
        if not prev:
            pos = ps - 1
            continue
        if ls._heading(prev):
            return None
        if prev.endswith(":") or prev.endswith("—") or re.search(r"(?:following|unless|except|if)\s*[:—-]?$",
                                                                   prev, re.I):
            return ps, pe
        if ENUM.match(prev):
            seen_items += 1
            if seen_items > 40:
                return None
            pos = ps - 1
            continue
        # continuation line of a previous item
        pos = ps - 1
    return None


def _items_after(passage: str, li: tuple[int, int]) -> list[tuple[int, int]]:
    """The enumerated items governed by lead-in ``li``: following lines that
    start with an enumerator at the same level, until a heading or a line of
    a higher level."""
    pos = li[1]
    items: list[list[int]] = []
    level = None
    for m in re.finditer(r"[^\n]*\n?", passage[pos:]):
        line = m.group(0)
        if not line:
            break
        s = pos + m.start()
        strip = line.strip()
        if not strip:
            continue
        if ls._heading(strip):
            break
        em = re.match(r"^\s*\(([^)]{1,4})\)", line)
        if em:
            lv = _level(em.group(1))
            if level is None:
                level = lv
            if lv == level:
                items.append([s, s + len(line.rstrip("\n"))])
                continue
            if _rank(lv) < _rank(level):
                break
        if items:
            items[-1][1] = s + len(line.rstrip("\n"))
        else:
            break
    return [tuple(i) for i in items]


def _level(tok: str) -> str:
    if tok.isdigit():
        return "num"
    if re.fullmatch(r"[ivxl]+", tok) and tok not in ("i", "v", "x", "l"):
        return "roman"
    if tok.isupper():
        return "upper"
    return "lower"


_RANKS = {"lower": 0, "num": 1, "roman": 2, "upper": 3}


def _rank(level: str) -> int:
    return _RANKS.get(level, 0)


def connective(passage: str, li: tuple[int, int], items: list[tuple[int, int]]) -> str:
    """'or' when the lead-in or the items mark alternatives, else 'and'."""
    head = passage[li[0]:li[1]]
    if ALT_MARKER.search(head):
        return "or"
    tails = [passage[s:e].rstrip() for s, e in items[:-1]]
    if tails and any(re.search(r"(?:;|,)\s*or$", t, re.I) for t in tails):
        return "or"
    return "and"


def kind_of(passage: str, li: tuple[int, int]) -> str:
    head = passage[li[0]:li[1]]
    if DEFINES_MARKER.search(head):
        return "definition"
    if PURPOSE_MARKER.search(head):
        return "purpose"
    # The connective must govern the items: within the lead-in's last words
    # ("..., unless the small unmanned aircraft:"), not a clause earlier on
    # ("must comply with ... when operating a small UAS:" is a plain list).
    if re.search(r"\b(?:unless|except|provided that|other than)\b(?:\s+\S+){0,5}\s*[:—-]?\s*$", head, re.I):
        return "exception"
    if re.search(r"\b(?:if|where|when|whenever)\b(?:\s+\S+){0,3}\s*[:—-]?\s*$", head, re.I):
        return "condition"
    if ALT_MARKER.search(head):
        return "alternatives"
    return "list"


# ------------------------------------------------------------ the pass

def _is_deontic(c: dict) -> bool:
    return (c.get("modality") or "none") != "none" or \
        (c.get("clause_type") or "") in ("norm", "condition", "remedy", "definition", "time_limit", "scope")


def structure_claims(claims: list[dict], passage: str) -> list[dict]:
    """Rewrite ``claims`` (from one passage, in reading order) so that limbs
    under one lead-in become one claim (union for alternatives and
    enumerated definitions, attached exception/condition/purpose for
    fragments). Claims not inside an enumeration are returned unchanged.
    Every rewritten quote is an exact slice of ``passage``."""
    cursor = 0
    placed = []
    for c in claims:
        span = place(c.get("source_quote") or "", passage, cursor)
        if span:
            cursor = span[0]
        placed.append((c, span))

    groups: dict[tuple[int, int], list[int]] = {}
    for i, (c, span) in enumerate(placed):
        if not span:
            continue
        li = lead_in(passage, span[0])
        if li and li[1] <= span[0] + 1:
            groups.setdefault(li, []).append(i)

    drop: set[int] = set()
    for li, members in groups.items():
        items = _items_after(passage, li)
        conn = connective(passage, li, items)
        kind = kind_of(passage, li)
        frags = [i for i in members if is_fragment(placed[i][0].get("source_quote") or "")]
        must_merge = conn == "or" or kind in ("definition", "exception", "condition", "purpose") \
            or bool(frags)
        if not must_merge:
            continue
        # the parent: a claim whose quote covers the lead-in
        parent = next((i for i, (c, sp) in enumerate(placed)
                       if sp and i not in members and i not in drop
                       and sp[0] < li[1] and sp[1] > li[0]), None)
        limbs = [placed[i][0].get("source_quote") for i in members]
        end = max([placed[i][1][1] for i in members] + ([items[-1][1]] if items else []))
        start = li[0] if parent is None else min(placed[parent][1][0], li[0])
        whole = passage[start:end].strip()
        struct = {"kind": "alternatives" if conn == "or" and kind in ("list", "alternatives") else kind,
                  "connective": conn, "lead_in": passage[li[0]:li[1]].strip(),
                  "limbs": [passage[s:e].strip() for s, e in items] or limbs}
        keep = parent if parent is not None else members[0]
        c = placed[keep][0]
        c["source_quote"] = whole
        c["structure"] = struct
        if c.get("source_sentence") and c["source_sentence"] in whole:
            c.pop("source_sentence", None)
        if kind == "definition":
            c["clause_type"] = "definition"
            c["quantifier"] = "definitional"
        elif kind in ("exception", "condition", "purpose") and parent is None:
            # the fragments' governing norm is the lead-in itself
            c["parent_quote"] = struct["lead_in"]
        conn_word = " or " if conn == "or" else " and "
        label = {"alternatives": "one of", "definition": "defined as", "exception": "unless",
                 "condition": "if", "purpose": "in order to", "list": "all of"}.get(struct["kind"], "")
        c["claim"] = (f"{(placed[parent][0]['claim'] if parent is not None else struct['lead_in'])[:160]}"
                      f" [{label}: " + conn_word.join(_short(x) for x in struct["limbs"]) + "]")[:600]
        for i in members:
            if i != keep:
                drop.add(i)
        if parent is not None and keep == parent:
            drop.update(i for i in members)
    out = [c for i, (c, _) in enumerate(placed) if i not in drop]
    return out


def _short(s: str, n: int = 80) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[:n - 1] + "…"


# ------------------------------------------------------------ hygiene

def designation(quote: str) -> dict | None:
    """'the term X is defined in § N' -> {term, cites}: a pointer to the
    defining provision, never a definition of X here (4b)."""
    m = _DEFINED_IN.search(quote or "")
    if not m:
        return None
    return {"term": m.group("term").strip(), "cites": m.group("cite").strip()}


def lacks_operative_words(claim: dict) -> str | None:
    """4c: the reason a claim must be reviewed when its quote is only a
    lead-in and does not contain the claim's own subject words."""
    quote = claim.get("source_quote") or ""
    subj = (claim.get("subject") or "").strip()
    if not quote or not subj or len(_norm(subj)) < 3:
        return None
    if f" {_stem(subj)} " in f" {_stem(quote)} ":
        return None
    q = quote.rstrip()
    leadish = q.endswith(":") or ALT_MARKER.search(q) or re.search(
        r"\b(?:the following|is grounds? for|includes?|are)\s*[:—-]?\s*$", q, re.I)
    if leadish:
        return f"quote is a lead-in that does not contain '{subj}'"
    return None


def apply_hygiene(claims: list[dict]) -> list[dict]:
    for c in claims:
        d = designation(c.get("source_quote") or "")
        if d:
            c["designation"] = d
            if (c.get("clause_type") or "") == "definition":
                c["clause_type"] = "other"
                c["quantifier"] = "some"
            c["note"] = ((c.get("note") or "") + f" [designation: '{d['term']}' is defined in "
                         f"{d['cites']}; not defined here]").strip()
            continue
        if not c.get("structure"):
            why = lacks_operative_words(c)
            if why:
                c["review_reason"] = why
        if not c.get("structure") and not c.get("parent_quote") and is_fragment(c.get("source_quote") or "") \
                and _is_deontic(c):
            c["review_reason"] = c.get("review_reason") or \
                "fragment without a parent norm (PC-26): quote starts mid-provision"
    return claims


# ------------------------------------------------------------ coverage

_RESERVED = re.compile(r"^\W*\[?\s*(?:reserved|removed)\s*\]?\W*$", re.I)


def coverage_gaps(text: str, claim_locators: list[str], act_id: str = "",
                  min_chars: int = 15, quotes: list[str] | None = None) -> list[dict]:
    """Sections and lettered paragraphs of ``text`` that no claim falls
    under: ``[{locator, start, end}]`` in source order (a gap's span covers
    its sub-items). A unit is covered by a claim whose locator is it or under
    it, or whose quote overlaps its text (a claim merged from a lead-in and
    its limbs covers the limbs). A section with no claim at all is one gap;
    otherwise each uncovered lettered paragraph is its own gap."""
    units = ls.split_units(text, act_id=act_id)
    locs = [l for l in claim_locators if l]
    spans_q: list[tuple[int, int]] = []
    for q in quotes or []:
        spans_q += occurrences(q, text)

    def covered(loc: str, s: int, e: int) -> bool:
        if any(l == loc or l.startswith(loc + "/") for l in locs):
            return True
        return any(qs < e and qe > s for qs, qe in spans_q)

    spans: dict[str, list[int]] = {}
    order: list[str] = []
    for u in units:
        if u.locator in ("unknown", "") or u.locator.startswith("rec_"):
            continue
        parts = u.locator.split("/")
        for depth in (1, 2):
            if len(parts) < depth:
                continue
            key = "/".join(parts[:depth])
            if depth == 2 and not parts[1].startswith(("pnt_", "par_")):
                continue
            if key not in spans:
                spans[key] = [u.offsets[0], u.offsets[1]]
                order.append(key)
            else:
                spans[key][1] = max(spans[key][1], u.offsets[1])
    gaps = []
    empty_sections = set()
    for key in order:
        s, e = spans[key]
        body = text[s:e]
        if "/" not in key:
            if not covered(key, s, e) and len(body.strip()) >= min_chars \
                    and not _RESERVED.match(body.strip()):
                empty_sections.add(key)
                gaps.append({"locator": key, "start": s, "end": e})
            continue
        if key.split("/")[0] in empty_sections:
            continue    # reported once, at section level
        if covered(key, s, e) or len(body.strip()) < min_chars or _RESERVED.match(body.strip()):
            continue
        gaps.append({"locator": key, "start": s, "end": e})
    return gaps


def gap_batches(text: str, gaps: list[dict], chunk_chars: int = 8000) -> list[dict]:
    """Group gap spans into extraction batches of at most ``chunk_chars``,
    each an exact slice of ``text`` with its starting locator."""
    out: list[dict] = []
    cur = None
    for g in gaps:
        if cur and g["start"] - cur["end"] < 200 and g["end"] - cur["start"] <= chunk_chars:
            cur["end"] = g["end"]
            cur["locators"].append(g["locator"])
            continue
        if cur:
            out.append(cur)
        cur = {"start": g["start"], "end": g["end"], "locators": [g["locator"]]}
    if cur:
        out.append(cur)
    return [{"text": text[b["start"]:b["end"]], "locator": b["locators"][0],
             "locators": b["locators"], "offset": b["start"]} for b in out]
