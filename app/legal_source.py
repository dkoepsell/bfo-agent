"""Source-aware ingestion for legal text (SPEC-legal-drafting.md section 2, L1).

A legal source is read into :class:`SourceUnit` records: one per paragraph or
point, each with its act, a structural locator ("art_4/pnt_7") and its
character span in the source. Extraction uses the units to

* chunk on article boundaries, so a chunk never loses its article heading;
* check that every claim's ``source_quote`` occurs verbatim in the text
  (whitespace and typographic quotes normalized, nothing else); and
* attach the locator of the unit the quote came from.

Only the plain-text reader is implemented (heading detection for "Article 4",
"Section 2", "Rule 7", "§ 164", DCFR "II.-6:101", numbered paragraphs and
lettered or numbered points). Structured readers (Formex 4, EUR-Lex XHTML,
Akoma Ntoso) are future work; a text with no detectable structure falls back
to locator "unknown", as the spec requires.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

LEGAL_GENRES = ("legislation", "model_rules", "policy")
GENRES = ("philosophy",) + LEGAL_GENRES


def is_legal_genre(genre: str | None) -> bool:
    return (genre or "").strip().lower() in LEGAL_GENRES


def normalize_genre(genre: str | None) -> str:
    g = (genre or "").strip().lower()
    return g if g in GENRES else "philosophy"


@dataclass
class SourceUnit:
    act_id: str
    act_title: str
    locator: str          # "art_4/par_1/pnt_7", "II.-6:101", "sec_164/par_1"
    kind: str             # definition|scope|establishment|conferral|norm|condition|remedy|other
    text: str             # verbatim, whitespace-normalized only
    offsets: tuple = field(default=(0, 0))   # (start, end) in the source text
    language: str = "en"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["offsets"] = list(self.offsets)
        return d


# --------------------------------------------------------------- act ids

_EU_ACT = re.compile(
    r"\b(Regulation|Directive|Decision)\s*\((EU|EC|EEC|EU,\s*Euratom|EC,\s*Euratom)\)"
    r"\s*(?:No\.?\s*)?(\d{4})/(\d{1,4})\b", re.I)
_EU_ACT_OLD = re.compile(
    r"\b(Regulation|Directive|Decision)\s+(?:\((?:EEC|EC)\)\s*)?(?:No\.?\s*)?"
    r"(\d{1,4})/(\d{2,4})/(EEC|EC|EU)\b", re.I)
_CELEX_TYPE = {"regulation": "R", "directive": "L", "decision": "D"}


def detect_act(text: str) -> tuple[str, str]:
    """Best-effort (act_id, act_title) from the first EU act cited in ``text``,
    or, failing that, a CFR part ("14 CFR 107").

    Returns CELEX ids ("32016R0679" for Regulation (EU) 2016/679). Returns
    ("", "") when nothing is recognised; the caller then relies on a
    user-supplied id, and definitions without one are flagged unscoped.
    """
    head = text[:4000]
    m = _EU_ACT.search(head)
    if m:
        kind, _, year, num = m.groups()
        return (f"3{year}{_CELEX_TYPE[kind.lower()]}{int(num):04d}",
                " ".join(m.group(0).split()))
    m = _EU_ACT_OLD.search(head)
    if m:
        kind, a, b, _ = m.groups()
        # Old style: "Directive 93/13/EEC" is year/number; "Regulation (EEC)
        # No 1408/71" is number/year.
        year, num = (a, b) if kind.lower() == "directive" or len(a) <= 2 and len(b) > 2 else (b, a)
        if len(year) == 2:
            year = ("19" if int(year) > 50 else "20") + year
        return (f"3{year}{_CELEX_TYPE[kind.lower()]}{int(num):04d}",
                " ".join(m.group(0).split()))
    m = _CFR_ACT.search(head)
    if m:
        title, part = m.group(1), m.group(2)
        return f"{title} CFR {part}", " ".join(m.group(0).split())
    m = _CFR_PART_HEAD.search(head)
    if m:
        return f"CFR {m.group(1)}", " ".join(m.group(0).split())
    return "", ""


# "14 CFR Part 107", "49 CFR part 830"; and, when no title number is given,
# the eCFR part heading "PART 107—SMALL UNMANNED AIRCRAFT SYSTEMS".
_CFR_ACT = re.compile(r"\b(\d{1,2})\s+C\.?F\.?R\.?\s+[Pp]art\s+(\d+)\b")
_CFR_PART_HEAD = re.compile(r"^\s*PART\s+(\d+)\s*[-–—]\s*([A-Z][A-Z ,;()'&-]+)$", re.M)


# ----------------------------------------------------- verbatim matching

_TYPO = str.maketrans({
    "‘": "'", "’": "'", "‚": "'", "‛": "'",
    "“": '"', "”": '"', "„": '"', "«": '"', "»": '"',
    "–": "-", "—": "-", "‑": "-", " ": " ",
})


def _normalize_with_map(s: str) -> tuple[str, list[int]]:
    """Collapse whitespace runs to one space and unify typographic quotes and
    dashes. Returns the normalized string and, per normalized char, the index
    of the original char it came from."""
    out: list[str] = []
    idx: list[int] = []
    prev_space = True  # strips leading whitespace
    for i, ch in enumerate(s.translate(_TYPO)):
        if ch.isspace():
            if not prev_space:
                out.append(" ")
                idx.append(i)
            prev_space = True
            continue
        out.append(ch)
        idx.append(i)
        prev_space = False
    if out and out[-1] == " ":
        out.pop()
        idx.pop()
    return "".join(out), idx


def normalize(s: str) -> str:
    return _normalize_with_map(s or "")[0]


def find_verbatim(quote: str, text: str) -> tuple[int, int] | None:
    """(start, end) of ``quote`` in ``text`` under whitespace/typography
    normalization, or None. Ellipses and paraphrase do not match: that is the
    point (spec 3.2, check ``paraphrase-provenance``)."""
    q = normalize(quote)
    if not q:
        return None
    t, idx = _normalize_with_map(text or "")
    pos = t.find(q)
    if pos < 0:
        return None
    return idx[pos], idx[pos + len(q) - 1] + 1


def quote_is_verbatim(quote: str, text: str) -> bool:
    return find_verbatim(quote, text) is not None


# ---------------------------------------------- structured readers (2.1)

# Block elements per format (local names, lower-cased): each starts a line.
# Everything else is inline, so "(7)" + "'controller' means ..." stay on one
# line and the plain-text reader below sees the structure it expects.
_BLOCKS = {
    "formex": {"article", "ti.art", "sti.art", "parag", "item", "title", "ti",
               "sti", "division", "gr.seq", "p", "preamble", "considerant"},
    "akn": {"article", "section", "chapter", "part", "title", "paragraph",
            "subparagraph", "point", "item", "heading", "intro", "wrapup",
            "preamble", "recital", "list", "alinea"},
    "jlt": {"article", "articlecaption", "articletitle", "paragraph", "item",
            "subitem1", "subitem2", "subitem3", "chapter", "section",
            "chaptertitle", "sectiontitle", "lawtitle"},
    "xhtml": {"p", "div", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6",
              "br", "table", "section", "article"},
    # eCFR (www.ecfr.gov versioner API, GPO bulk XML): DIV1 to DIV9 nest
    # title to section; each carries a HEAD ("§ 107.31 Visual line of sight
    # aircraft operation."), which must stay a line of its own so the reader
    # sees the section heading.
    "ecfr": {"div1", "div2", "div3", "div4", "div5", "div6", "div7", "div8", "div9",
             "head", "hd", "p", "fp", "extract", "auth", "source", "cita", "edno",
             "secauth", "appro", "note", "li"},
}
# Inline elements that must be followed by a line break (JLT puts the
# article number in ArticleTitle *after* the caption).
_LINE_AFTER = {"jlt": {"articletitle", "articlecaption"}}


_CFR_SECTION_LINE = re.compile(r"(?m)^\s*§\s*\d+\.\d+[a-z]?\b")
_CFR_STRUCT_HEAD = re.compile(r"(?m)^\s*(?:PART\s+\d+\s*[-–—]|Subpart\s+[A-Z]{1,2}\s*[-–—])")


def is_cfr_plaintext(text: str) -> bool:
    """Plain text laid out as CFR: section lines "§ 107.31 ..." (two or
    more), or one with a PART/Subpart heading."""
    sample = (text or "")[:400_000]
    secs = len(_CFR_SECTION_LINE.findall(sample))
    return secs >= 2 or (secs >= 1 and bool(_CFR_STRUCT_HEAD.search(sample)))


def detect_format(raw: str) -> str:
    """"formex" | "akn" | "jlt" | "ecfr" | "xhtml" | "cfr-text" | "text".

    "cfr-text": plain text with CFR structure (two or more "§ 107.31"
    section lines, or a "PART 107—" / "Subpart A—" heading with one): a
    legislation source even though it carries no markup."""
    head = (raw or "").lstrip()[:5000]
    if not head.startswith("<"):
        return "cfr-text" if is_cfr_plaintext(raw or "") else "text"
    low = head.lower()
    if "<akomantoso" in low:
        return "akn"
    if re.search(r"<(formex|act|cons\.act|ti\.art|enacting\.terms)\b", low):
        return "formex"
    if "<law" in low and ("<lawbody" in low or "<article num" in low or "<lawnum" in low):
        return "jlt"
    if re.search(r"<(ecfr|div[1-9])\b[^>]*\btype=\"(?:title|chapter|subchap|part|subpart|section)\"", low) \
            or "<ecfr" in low:
        return "ecfr"
    if "<html" in low or "<body" in low or "<p" in low or "<div" in low:
        return "xhtml"
    return "text"


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _emit_text(parts: list[str]) -> str:
    text = "".join(parts)
    lines = [re.sub(r"[ \t ]+", " ", ln).strip() for ln in text.split("\n")]
    lines = [ln for ln in lines if ln]
    # A line holding only a point or paragraph number ("(7)", "1.", "(a)")
    # belongs to the text after it (EUR-Lex puts them in separate cells).
    out: list[str] = []
    carry = ""
    for ln in lines:
        if _NUMBER_ONLY.match(ln):
            carry = (carry + " " + ln).strip()
            continue
        out.append((carry + " " + ln).strip() if carry else ln)
        carry = ""
    if carry:
        out.append(carry)
    return "\n\n".join(out)


_NUMBER_ONLY = re.compile(r"^(?:\(\w{1,4}\)|\d{1,3}\.|[ivxlc]{1,6}\.)$")


def _xml_to_text(raw: str, fmt: str) -> str:
    import xml.etree.ElementTree as ET

    blocks = _BLOCKS[fmt]
    after = _LINE_AFTER.get(fmt, set())
    parts: list[str] = []

    def walk(el):
        tag = _local_tag(el.tag) if isinstance(el.tag, str) else ""
        if tag in ("note", "authorialnote", "footnote", "ref.doc.oj") and fmt != "ecfr":
            if el.tail:
                parts.append(el.tail)
            return
        if tag in blocks:
            parts.append("\n")
        if el.text:
            parts.append(el.text)
        for ch in el:
            walk(ch)
        if tag in blocks or tag in after:
            parts.append("\n")
        else:
            parts.append(" " if tag else "")
        if el.tail:
            parts.append(el.tail)

    root = ET.fromstring(raw.encode("utf-8") if isinstance(raw, str) else raw)
    if fmt == "ecfr":
        cite = _ecfr_citation(root)
        if cite:
            parts.append(cite + "\n")
    walk(root)
    return _emit_text(parts)


def _ecfr_citation(root) -> str:
    """'14 CFR Part 107' from the eCFR XML, when it says so: the
    hierarchy_metadata attribute (JSON with a 'citation') that the versioner
    API puts on each DIV, or a title number on an enclosing DIV1."""
    import json as _json
    for el in root.iter():
        meta = el.attrib.get("hierarchy_metadata") or el.attrib.get("HIERARCHY_METADATA")
        if meta:
            try:
                cite = _json.loads(meta).get("citation")
            except ValueError:
                cite = None
            if cite:
                return str(cite)
    title = part = None
    for el in root.iter():
        typ = (el.attrib.get("TYPE") or el.attrib.get("type") or "").upper()
        n = el.attrib.get("N") or el.attrib.get("n")
        if typ == "TITLE" and n and not title:
            title = n
        if typ == "PART" and n and not part:
            part = n
    return f"{title} CFR Part {part}" if title and part else ""


def _html_to_text(raw: str) -> str:
    from html.parser import HTMLParser

    blocks = _BLOCKS["xhtml"]

    class P(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.parts: list[str] = []
            self.td = 0
            self.skip = 0

        def handle_starttag(self, tag, attrs):
            if tag in ("script", "style", "head"):
                self.skip += 1
            elif tag == "td":
                self.td += 1
                self.parts.append(" ")
            elif tag in blocks and not (self.td and tag in ("p", "div", "br")):
                self.parts.append("\n")

        def handle_endtag(self, tag):
            if tag in ("script", "style", "head"):
                self.skip = max(0, self.skip - 1)
            elif tag == "td":
                self.td = max(0, self.td - 1)
            elif tag in blocks and not (self.td and tag in ("p", "div")):
                self.parts.append("\n")

        def handle_data(self, data):
            if not self.skip:
                self.parts.append(data)

    p = P()
    p.feed(raw)
    return _emit_text(p.parts)


def to_text(raw: str) -> tuple[str, str]:
    """(plain text with one structural unit per line, detected format).

    Plain text is returned unchanged. A structured source whose markup cannot
    be parsed falls back to its tag-stripped text (format "text"), which the
    reader then treats as unstructured where it finds no headings."""
    fmt = detect_format(raw)
    if fmt in ("text", "cfr-text"):
        return raw, fmt
    try:
        if fmt == "xhtml":
            return _html_to_text(raw), fmt
        return _xml_to_text(raw, fmt), fmt
    except Exception:
        try:
            return _html_to_text(raw), "text"
        except Exception:
            return re.sub(r"<[^>]+>", " ", raw), "text"


# ---------------------------------------------------------- the reader

_ARTICLE = re.compile(r"^\s*(?:Article|ARTICLE|Art\.)\s+(\d+[a-z]?)\b\.?\s*(.*)$")
_SECTION = re.compile(r"^\s*(?:Section|SECTION|Sec\.)\s+(\d+[a-z]?)\b\.?\s*(.*)$")
_RULE = re.compile(r"^\s*(?:Rule|RULE)\s+(\d+[a-z]?)\b\.?\s*(.*)$")
_PARA_SIGN = re.compile(r"^\s*§+\s*(\d+(?:\.\d+)?[a-z]?)\b\.?\s*(.*)$")
_DCFR = re.compile(r"^\s*([IVX]+\.\s?[-–]\s?\d+:\d+[a-z]?)\b\s*(.*)$")
_PARAGRAPH = re.compile(r"^\s*(\d{1,3})\.\s+\S")
_POINT = re.compile(r"^\s*\((\d{1,3}|[a-z]{1,4})\)\s+\S")
# A recital number alone on its line, as EUR-Lex text and copy-paste give it:
# "(18)" with the recital on the following lines.
_NUMBER_LINE = re.compile(r"^\s*\((\d{1,3})\)\s*$")
# The preamble ends at the enacting formula (or the first heading).
_ENACTING = re.compile(r"\bHAVE ADOPTED THIS\b|\bHAS ADOPTED THIS\b|\bBE IT ENACTED\b")


def _heading(line: str) -> tuple[str, str] | None:
    for rx, prefix in ((_ARTICLE, "art_"), (_SECTION, "sec_"), (_RULE, "rule_"),
                       (_PARA_SIGN, "sec_"), (_DCFR, "")):
        m = rx.match(line)
        if m:
            loc = prefix + re.sub(r"\s+", "", m.group(1)).replace("–", "-")
            return loc, m.group(2).strip()
    return None


_KIND_RULES = (
    ("definition", re.compile(r"\bmeans\b|\bshall mean\b|\bshall be understood\b|\bis defined as\b", re.I)),
    ("scope", re.compile(r"\b(?:applies|shall (?:not )?apply) to\b|\bshall not apply\b", re.I)),
    ("establishment", re.compile(r"\bis hereby established\b|\blegal personality\b", re.I)),
    ("remedy", re.compile(r"\blodge a complaint\b|\bjudicial remedy\b|\bshall be liable\b|"
                          r"\badministrative fines?\b|\bcompensation\b|\bpenalt(?:y|ies)\b", re.I)),
    ("conferral", re.compile(r"\bshall (?:designate|appoint)\b|\bshall be appointed\b|"
                             r"\bshall have the power\b|\bis empowered\b", re.I)),
    ("condition", re.compile(r"^\s*(?:\(\w+\)\s*)?(?:where|in the case of|if)\b", re.I)),
    ("norm", re.compile(r"\bshall\b|\bmay\b|\bis entitled to\b|\bhas the right\b|\bmust\b", re.I)),
)


def classify_kind(text: str) -> str:
    for kind, rx in _KIND_RULES:
        if rx.search(text):
            return kind
    return "other"


_POINT_RANK = {"lower": 0, "num": 1, "roman": 2, "upper": 3}
_ROMAN_TOK = re.compile(r"^(?:i{1,3}|iv|v|vi{1,3}|ix|x|xi{1,3}|xiv|xv|xvi{1,3}|xix|xx)$")


def _point_level(tok: str, stack: list[tuple[str, str]]) -> str:
    """Level of a point token: "a" lower, "1" num, "ii" roman, "A" upper.
    "i", "v", "x" are letters when they follow "h", "u", "w" at the letter
    level, roman numerals when a numbered point is open."""
    if tok.isdigit():
        return "num"
    if tok.isupper():
        return "upper"
    if _ROMAN_TOK.match(tok):
        prev_letter = next((t for lv, t in reversed(stack) if lv == "lower"), None)
        if len(tok) == 1 and prev_letter and ord(tok) == ord(prev_letter) + 1 \
                and not any(lv == "num" for lv, _ in stack[stack.index(("lower", prev_letter)) + 1:]):
            return "lower"
        if any(lv in ("num", "roman") for lv, _ in stack):
            return "roman"
        if len(tok) > 1:
            return "roman"
    return "lower"


def split_units(text: str, act_id: str = "", act_title: str = "",
                language: str = "en", base_offset: int = 0,
                initial_locator: str = "") -> list[SourceUnit]:
    """Read plain legal text into paragraph/point units.

    A heading line ("Article 4", "§ 164") opens a new top-level locator; a
    numbered paragraph ("1. ...") and a lettered or numbered point ("(a) ...",
    "(7) ...") open sub-locators. Text before any heading is one unit with
    locator ``initial_locator`` or "unknown". In the preamble (before the
    first heading or the enacting formula) a numbered paragraph is a recital:
    locator ``rec_N``, kind "recital", whether its number shares the line
    ("(18) Natural persons ...") or stands alone above it.
    """
    units: list[SourceUnit] = []
    top = initial_locator or ""
    par = pnt = ""
    # Nested points, outermost first: [(level, token)]. CFR nests
    # (a) > (1) > (i) > (A); EU text uses one level under a paragraph.
    stack: list[tuple[str, str]] = []
    cur_start: int | None = None
    cur_loc = ""
    preamble = not top or top.startswith("rec_")

    def flush(end: int):
        nonlocal cur_start
        if cur_start is None:
            return
        raw = text[cur_start:end]
        body = normalize(raw)
        if body:
            loc = cur_loc or "unknown"
            units.append(SourceUnit(
                act_id=act_id, act_title=act_title,
                locator=loc,
                kind="recital" if loc.startswith("rec_") else classify_kind(body),
                text=body,
                offsets=(base_offset + cur_start, base_offset + end),
                language=language))
        cur_start = None

    pos = 0
    for line in text.splitlines(keepends=True):
        start, pos = pos, pos + len(line)
        stripped = line.strip()
        if not stripped:
            continue
        h = _heading(stripped)
        if h and len(stripped) < 200:
            flush(start)
            top, par, pnt = h[0], "", ""
            stack = []
            preamble = False
            continue
        if preamble and _ENACTING.search(stripped):
            flush(start)
            preamble = False
            top, par, pnt = "", "", ""
            stack = []
            cur_loc, cur_start = "", start
            continue
        if preamble:
            m_rec = _NUMBER_LINE.match(line) or _POINT.match(line)
            if m_rec and m_rec.group(1).isdigit():
                flush(start)
                top, par, pnt = f"rec_{m_rec.group(1)}", "", ""
                cur_loc, cur_start = top, start
                continue
        m_par = _PARAGRAPH.match(line)
        m_pnt = None if m_par else _POINT.match(line)
        if m_par or m_pnt or cur_start is None:
            flush(start)
            if m_par:
                par, pnt = m_par.group(1), ""
                stack = []
            elif m_pnt:
                pnt = m_pnt.group(1)
                lv = _point_level(pnt, stack)
                while stack and _POINT_RANK[stack[-1][0]] >= _POINT_RANK[lv]:
                    stack.pop()
                stack.append((lv, pnt))
            parts = [p for p in (top, f"par_{par}" if par else "") if p] + \
                [f"pnt_{t}" for _, t in stack]
            cur_loc = "/".join(parts)
            cur_start = start
    flush(len(text))
    return units


def has_structure(units: list[SourceUnit]) -> bool:
    return any(u.locator != "unknown" for u in units)


def locate(quote: str, units: list[SourceUnit]) -> SourceUnit | None:
    """The unit whose text contains ``quote`` verbatim; for a quote spanning
    units, the first unit it starts in. None when the quote is not found."""
    q = normalize(quote)
    if not q:
        return None
    for u in units:
        if q in u.text:
            return u
    joined = ""
    starts = []
    for u in units:
        starts.append(len(joined))
        joined += u.text + " "
    pos = joined.find(q)
    if pos < 0:
        return None
    owner = None
    for u, s in zip(units, starts):
        if s <= pos:
            owner = u
    return owner


def chunk_units(text: str, chunk_chars: int = 8000) -> list[dict]:
    """Chunk legal text on top-level heading boundaries.

    Returns ``[{"text": str, "offset": int, "locator": str}]`` where ``offset``
    is the chunk's start in ``text`` and ``locator`` the top-level locator in
    force at that point (so a chunk that begins mid-article still knows its
    article). Every chunk's text is an exact slice of the source.
    """
    text = text.replace("\r\n", "\n")
    # Top-level heading positions.
    marks: list[tuple[int, str]] = []
    pos = 0
    preamble = True
    for line in text.splitlines(keepends=True):
        h = _heading(line.strip()) if line.strip() and len(line.strip()) < 200 else None
        if h:
            marks.append((pos, h[0]))
            preamble = False
        elif preamble and _ENACTING.search(line):
            preamble = False
        elif preamble:
            # Recitals are boundaries too, so a chunk that starts inside the
            # preamble knows which recital it is in.
            m = _NUMBER_LINE.match(line) or _POINT.match(line)
            if m and m.group(1).isdigit():
                marks.append((pos, f"rec_{m.group(1)}"))
        pos += len(line)
    bounds = [0] + [p for p, _ in marks if p > 0] + [len(text)]
    sections = [(bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1)
                if bounds[i + 1] > bounds[i]]

    def loc_at(off: int) -> str:
        loc = ""
        for p, l in marks:
            if p <= off:
                loc = l
        return loc

    chunks: list[dict] = []
    cur_s = cur_e = None
    for s, e in sections:
        if e - s > chunk_chars:
            if cur_s is not None:
                chunks.append((cur_s, cur_e))
                cur_s = None
            # Split an oversize section on blank lines, then hard.
            i = s
            while i < e:
                j = min(e, i + chunk_chars)
                if j < e:
                    cut = text.rfind("\n\n", i + chunk_chars // 2, j)
                    if cut <= i:
                        cut = text.rfind("\n", i + chunk_chars // 2, j)
                    j = cut + 1 if cut > i else j
                chunks.append((i, j))
                i = j
            continue
        if cur_s is None:
            cur_s, cur_e = s, e
        elif e - cur_s <= chunk_chars:
            cur_e = e
        else:
            chunks.append((cur_s, cur_e))
            cur_s, cur_e = s, e
    if cur_s is not None:
        chunks.append((cur_s, cur_e))
    return [{"text": text[s:e], "offset": s, "locator": loc_at(s)}
            for s, e in chunks if text[s:e].strip()]
