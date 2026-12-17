"""Fine-grained source locators for non-legal genres (SPEC-extraction-
precision 4.5).

``legal_source`` gives every legal unit a structural locator ("sec_107.31",
"art_4/pnt_7"). This module applies the same discipline to scientific,
philosophical and general texts, from plain-text headings:

* "Chapter 3" / "CHAPTER III"                   -> chap_3
* "Part I" / "PART ONE"                          -> part_1
* "3.2 Methods", "2.1.4 Sampling", "Section 3"   -> sec_3.2, sec_2.1.4, sec_3
* "Abstract", "Methods", "Results", ...          -> sec_methods
* Spinoza-style numbered elements within a Part:
  "PROPOSITION VIII", "PROP. 8"                  -> prop_IP8
  "DEFINITION III", "DEF. 3"                     -> prop_ID3
  "AXIOM IV"                                     -> prop_IA4
  and a bare "IP8" / "ID3" heading.

Locators nest ("chap_3/sec_3.2"), so ``meta:sourceLocator`` is as precise as
the text's own structure, and the attribution check has units to test.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_ROMAN = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100}
_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
          "eight": 8, "nine": 9, "ten": 10}


def _roman(s: str) -> int | None:
    s = (s or "").upper()
    if not s or any(ch not in _ROMAN for ch in s):
        return None
    total = 0
    for i, ch in enumerate(s):
        v = _ROMAN[ch]
        total += -v if i + 1 < len(s) and _ROMAN[s[i + 1]] > v else v
    return total


def _num(s: str) -> int | None:
    s = (s or "").strip().rstrip(".")
    if s.isdigit():
        return int(s)
    return _WORDS.get(s.lower()) or _roman(s)


def _to_roman(n: int) -> str:
    out = ""
    for v, r in ((1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"),
                 (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")):
        while n >= v:
            out += r
            n -= v
    return out


_NUMTOK = r"(\d+|[IVXLC]+|one|two|three|four|five|six|seven|eight|nine|ten)"
_PART = re.compile(r"^\s*PART\s+" + _NUMTOK + r"\b\.?", re.I)
_CHAPTER = re.compile(r"^\s*CHAPTER\s+" + _NUMTOK + r"\b\.?", re.I)
_SECTION_WORD = re.compile(r"^\s*(?:Section|SECTION|§)\s*(\d+(?:\.\d+)*)\b")
_NUMBERED = re.compile(r"^\s*(\d{1,2}(?:\.\d{1,2}){0,3})\.?\s+([A-Z][^\n]{1,70})$")
_NAMED = re.compile(r"^\s*(abstract|introduction|background|methods?|materials and methods|results|"
                    r"discussion|conclusions?|limitations|references|appendix|preface|"
                    r"definitions|axioms|postulates|lemmas?|scholium|appendix)\s*:?\s*$", re.I)
_ELEMENT = re.compile(r"^\s*(PROPOSITION|PROP\.|DEFINITION|DEFINITIONS?|DEF\.|AXIOM|AX\.|POSTULATE|POST\.|"
                      r"LEMMA|COROLLARY|COROLL\.)\s+" + _NUMTOK + r"\b\.?", re.I)
_BARE = re.compile(r"^\s*([IV]+)(P|D|A|Post)(\d+)\b")
_ENUM_ITEM = re.compile(r"^\s*([IVXL]+)\.\s+\S")     # "III. By substance I mean ..."

_ELEM_CODE = {"prop": "P", "def": "D", "ax": "A", "pos": "Post", "lem": "L", "cor": "C"}


@dataclass
class Section:
    locator: str
    offset: int
    heading: str


def split_sections(text: str) -> list[Section]:
    """Heading-derived sections of ``text`` in order. Empty when the text has
    no recognisable structure."""
    out: list[Section] = []
    part = chap = None
    sec: str | None = None
    elem_kind: str | None = None        # inside "DEFINITIONS"/"AXIOMS" lists
    off = 0
    for line in (text or "").splitlines(keepends=True):
        raw = line.rstrip("\n")
        stripped = raw.strip()
        loc = None
        if stripped and len(stripped) <= 90:
            if m := _PART.match(raw):
                n = _num(m.group(1))
                if n:
                    part, chap, sec, elem_kind = n, None, None, None
                    loc = f"part_{n}"
            elif m := _CHAPTER.match(raw):
                n = _num(m.group(1))
                if n:
                    chap, sec, elem_kind = n, None, None
                    loc = _join(part, chap, None)
            elif m := _BARE.match(raw):
                loc = _join(None, chap, None) + "/" if chap else ""
                loc = f"{loc}prop_{m.group(1)}{m.group(2)}{m.group(3)}".lstrip("/")
            elif m := _ELEMENT.match(raw):
                n = _num(m.group(2))
                kind = m.group(1).lower()[:3]
                if n:
                    loc = _element(part, chap, kind, n)
            elif m := _SECTION_WORD.match(raw):
                sec, elem_kind = m.group(1), None
                loc = _join(part, chap, sec)
            elif m := _NUMBERED.match(raw):
                if not re.search(r"[.;:,]\s*$", stripped) or len(stripped) < 50:
                    sec, elem_kind = m.group(1), None
                    loc = _join(part, chap, sec)
            elif m := _NAMED.match(raw):
                name = m.group(1).lower()
                if name.startswith(("definition", "axiom", "postulate", "lemma")):
                    elem_kind = name[:3]
                sec = re.sub(r"\W+", "_", name)
                loc = _join(part, chap, sec)
            elif elem_kind and (m := _ENUM_ITEM.match(raw)):
                n = _roman(m.group(1))
                if n:
                    loc = _element(part, chap, elem_kind, n)
        if loc:
            out.append(Section(loc, off, stripped[:90]))
        off += len(line)
    return out


def _join(part, chap, sec) -> str:
    bits = []
    if part:
        bits.append(f"part_{part}")
    if chap:
        bits.append(f"chap_{chap}")
    if sec:
        bits.append(f"sec_{sec}")
    return "/".join(bits)


def _element(part, chap, kind: str, n: int) -> str:
    code = _ELEM_CODE.get(kind, kind[:1].upper())
    prefix = _to_roman(part) if part else ""
    base = _join(None, chap, None)
    return (base + "/" if base else "") + f"prop_{prefix}{code}{n}"


def locator_at(sections: list[Section], offset: int, default: str = "") -> str:
    """The locator of the section containing ``offset``."""
    best = default
    for s in sections:
        if s.offset <= offset:
            best = s.locator
        else:
            break
    return best


def locate(quote: str, text: str, sections: list[Section] | None = None,
           default: str = "") -> str:
    """Locator of the section of ``text`` where ``quote`` appears (by exact,
    then whitespace-normalised, then leading-words match)."""
    if not quote or not text:
        return default
    sections = split_sections(text) if sections is None else sections
    i = text.find(quote)
    if i < 0:
        words = quote.split()
        probe = " ".join(words[:8])
        norm = re.sub(r"\s+", " ", text)
        j = norm.find(probe) if probe else -1
        if j < 0:
            return default
        # map the normalised offset back approximately
        i = _denorm_offset(text, j)
    return locator_at(sections, i, default)


def _denorm_offset(text: str, norm_offset: int) -> int:
    n = 0
    prev_space = False
    for i, ch in enumerate(text):
        if n >= norm_offset:
            return i
        if ch.isspace():
            if not prev_space:
                n += 1
            prev_space = True
        else:
            n += 1
            prev_space = False
    return len(text)


def chunk_locators(text: str, chunks: list[str]) -> list[str]:
    """Starting locator of each chunk of ``text`` (chunks in order)."""
    sections = split_sections(text)
    out, pos = [], 0
    for c in chunks:
        i = text.find(c[:200], pos) if c else -1
        if i < 0:
            i = pos
        out.append(locator_at(sections, i, ""))
        pos = max(pos, i)
    return out
