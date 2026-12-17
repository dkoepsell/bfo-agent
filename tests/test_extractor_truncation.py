"""A response cut off at max_tokens must not lose the chunk: the extractor
splits the passage and extracts each half (prod 2026-12-17: 14 CFR 107
chunk 4 returned 500 on truncated JSON)."""
from __future__ import annotations

import json
from types import SimpleNamespace

from app.extractor import ClaimExtractor

PASSAGE = "\n".join(
    f"§ 107.{n} Rule {n}.\n(a) A person operating a small unmanned aircraft must comply with "
    f"requirement number {n}, which applies to every remote pilot in command at all times." * 2
    for n in range(100, 130))


def _resp(text, stop):
    return SimpleNamespace(content=[SimpleNamespace(text=text)], stop_reason=stop,
                           usage=SimpleNamespace(input_tokens=1, output_tokens=1,
                                                 cache_read_input_tokens=0,
                                                 cache_creation_input_tokens=0))


class FakeClient:
    def __init__(self, limit):
        self.limit, self.calls = limit, []
        self.messages = SimpleNamespace(create=self.create)

    def create(self, **kw):
        prompt = kw["messages"][0]["content"]
        self.calls.append(len(prompt))
        if len(prompt) > self.limit:
            return _resp('{"claims": [{"claim": "cut', "max_tokens")
        first = [ln for ln in prompt.splitlines() if ln.startswith("(a) ")]
        quote = first[0][4:60] if first else ""
        return _resp(json.dumps({"claims": [{"claim": "c", "source_quote": quote,
                                             "confidence": "high"}]}), "end_turn")


def _extractor(limit):
    x = ClaimExtractor.__new__(ClaimExtractor)
    x.client = FakeClient(limit)
    x.model = "fake"
    x._on_usage = None
    for attr in ("usage", "_usage"):
        setattr(x, attr, getattr(x, attr, None))
    return x


def test_legal_chunk_truncated_output_is_split_not_lost():
    x = _extractor(limit=len(PASSAGE) // 2 + 3000)
    claims = x.extract_legal_chunk(PASSAGE, act_id="14 CFR 107", act_title="14 CFR 107")
    assert len(x.client.calls) >= 3, "first call truncated, then two halves"
    assert claims, "claims from the halves are returned"
    assert all(c["locator"].startswith("sec_107.") for c in claims)


def test_plain_chunk_truncated_output_is_split():
    x = _extractor(limit=len(PASSAGE) // 2 + 3000)
    x.extract_chunk(PASSAGE)
    assert len(x.client.calls) >= 3
