"""Fetch the Part 107 benchmark sources from the eCFR versioner API.

Run this on the host that runs bfo-agent (the eCFR must be reachable). It
writes, under ``evaluation/legal/cfr107/sources/``:

    14cfr107.xml / 14cfr107.txt     Part 107 (the extraction source)
    14cfr1_1.xml / 14cfr1_1.txt     14 CFR 1.1 (definitions Part 107 relies on: night, aircraft)
    49cfr830.xml / 49cfr830.txt     49 CFR 830.2 and 830.5 (NTSB definitions and notification)
    manifest.json                   currency date, URL and SHA-256 of every file

The text files are produced by ``app.legal_source.to_text`` so the benchmark
scores exactly what the pipeline ingests. Pin the date (``--date``) to make a
run reproducible; the default is the latest issue date eCFR reports for each
title.

    python -m evaluation.legal.cfr107.fetch_sources [--date YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from app.legal_source import to_text  # noqa: E402

OUT = Path(__file__).resolve().parent / "sources"
API = "https://www.ecfr.gov/api/versioner/v1"

# (name, title, query) - query is appended to the full-text URL
SOURCES = [
    ("14cfr107", 14, "part=107"),
    ("14cfr1_1", 14, "part=1&section=1.1"),
    ("49cfr830_2", 49, "part=830&section=830.2"),
    ("49cfr830_5", 49, "part=830&section=830.5"),
]


def get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "bfo-agent-benchmark/1.0"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def latest_date(title: int) -> str:
    titles = json.loads(get(f"{API}/titles.json"))
    for t in titles.get("titles", []):
        if int(t.get("number", -1)) == title:
            return t["latest_issue_date"]
    raise SystemExit(f"title {title} not found in eCFR titles.json")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None, help="eCFR currency date, YYYY-MM-DD")
    args = ap.parse_args(argv)
    OUT.mkdir(parents=True, exist_ok=True)
    manifest = {"fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "api": API, "files": []}
    for name, title, query in SOURCES:
        date = args.date or latest_date(title)
        url = f"{API}/full/{date}/title-{title}.xml?{query}"
        raw = get(url)
        (OUT / f"{name}.xml").write_bytes(raw)
        text, fmt = to_text(raw.decode("utf-8", errors="replace"))
        (OUT / f"{name}.txt").write_text(text, encoding="utf-8")
        for f in (f"{name}.xml", f"{name}.txt"):
            manifest["files"].append({
                "file": f, "title": title, "query": query, "date": date, "url": url,
                "sha256": hashlib.sha256((OUT / f).read_bytes()).hexdigest(),
                "bytes": (OUT / f).stat().st_size, "format": fmt if f.endswith(".txt") else "xml"})
        print(f"{name}: {date} {len(raw):,} bytes -> {name}.txt ({fmt})")
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print("manifest:", OUT / "manifest.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
