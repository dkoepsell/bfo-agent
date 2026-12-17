"""Evidence tiers for definitions (SPEC-extraction-precision.md 4.3).

A definition keeps the tier of the source that states it: binding law,
agency guidance, primary research, secondary literature, or other. A
definition is never credited to a higher tier than the one that states it.
"""
from __future__ import annotations

import re

TIERS = ("binding", "guidance", "primary research", "secondary", "other")
_RANK = {t: i for i, t in enumerate(TIERS)}   # lower index = higher tier

_GUIDANCE = re.compile(r"\b(guidance|advisory circular|\bAC\s*\d|faq|frequently asked|guide(?:line)?s?|"
                       r"handbook|manual|notice|policy statement|interpretation|bulletin|"
                       r"recommendation|opinion of the|guidelines)\b", re.I)
_BINDING = re.compile(r"\b(\d+\s*(?:CFR|U\.?S\.?C\.?)\b|regulation|directive|statute|act\b|code\b|"
                      r"constitution|treaty|convention|ordinance|decision \(eu\)|public law)", re.I)
_SECONDARY = re.compile(r"\b(review|textbook|encyclopa?edia|glossary|commentary|dictionary|"
                        r"survey|overview|handbook)\b", re.I)
_PRIMARY = re.compile(r"\b(trial|study|cohort|experiment|methods|results|journal|doi:|"
                      r"label|prescribing information)\b", re.I)


def normalise(tier: str | None) -> str | None:
    t = (tier or "").strip().lower().replace("_", " ").replace("-", " ")
    return t if t in _RANK else None


def tier_for_claim(claim: dict | None) -> str | None:
    """The tier of the source a claim comes from: an explicit
    ``evidence_tier`` on the claim (or its job), else inferred from the act
    and genre. None when nothing indicates a tier."""
    if not claim:
        return None
    explicit = normalise(claim.get("evidence_tier"))
    if explicit:
        return explicit
    title = " ".join(str(claim.get(k) or "") for k in ("act_title", "act_id", "source_title"))
    genre = (claim.get("genre") or "").lower()
    if title.strip():
        if _GUIDANCE.search(title):
            return "guidance"
        if _BINDING.search(title):
            return "binding"
        if _SECONDARY.search(title):
            return "secondary"
        if _PRIMARY.search(title):
            return "primary research"
    if genre in ("legislation", "regulation", "statute", "legal"):
        return "binding" if claim.get("act_id") else None
    if genre in ("scientific", "science", "clinical"):
        return "primary research"
    return None


def clamp(proposed: str | None, source: str | None) -> str | None:
    """The lower (weaker) of two tiers; either may be None."""
    p, s = normalise(proposed), normalise(source)
    if p and s:
        return p if _RANK[p] >= _RANK[s] else s
    return s or p


def higher(a: str | None, b: str | None) -> bool:
    """True when tier ``a`` outranks tier ``b``."""
    a, b = normalise(a), normalise(b)
    return bool(a and b and _RANK[a] < _RANK[b])
