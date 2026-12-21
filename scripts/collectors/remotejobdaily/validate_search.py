#!/usr/bin/env python3
"""
Validate search-index matching against the original RemoteJobDaily website.

Set-level parity check: runs the faithful reimplementation of the site's search
JS (site_search_sim.js, extracted from the live site and verified
byte-identical to the JS embedded in the local snapshot) against the SAME
snapshot and shards used by the Python implementation, then compares the
matched posting-ID SETS (and the titles of jobs without a numeric ID) for every
query. Unit tests alone cannot establish parity; this script does.

Requires `node` on PATH. Exit code is non-zero if any query diverges.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from jobhunter.remotejobdaily.source import load_snapshot
from jobhunter.remotejobdaily.search_index import search_jobs
from jobhunter.root import RootError, require_root

try:
    ROOT = require_root()
except RootError as exc:
    print(f"ERROR: {exc}", file=sys.stderr)
    raise SystemExit(1)

SIMULATOR = Path(__file__).resolve().parent / "site_search_sim.js"

# Queries cover the required behaviours plus edge cases:
#   plain keywords, multi-word AND, stop-word-only, accent folding,
#   in-word +/#/., dot handling, one-character tokens, NFKD ellipsis expansion.
TEST_QUERIES = [
    "angular", "react", "python",
    "python developer", "c++ developer", "c# .net", "api+ui",
    "design", "réact", "junior…senior",
    "the of and", "a", "r",
]


def run_site_simulator(snapshot: Path, shards_dir: Path, queries: list[str]) -> list[dict]:
    """Run the Node.js site-JS simulator and return its per-query results."""
    cmd = ["node", str(SIMULATOR),
           str(snapshot), str(shards_dir), *queries]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"site simulator failed:\n{proc.stderr}")
    return json.loads(proc.stdout)


def compare_query(query: str, py_hits: list[dict], site: dict) -> list[str]:
    """Return a list of human-readable discrepancies between the two sides."""
    problems: list[str] = []
    py_ids = sorted(j["n"] for j in py_hits if j.get("n") is not None)
    site_ids = sorted(site["ids"])
    py_no_n = sorted(str(j.get("t", "")) for j in py_hits if j.get("n") is None)
    site_no_n = sorted(site["no_n_titles"])

    if len(py_hits) != site["total"]:
        problems.append(f"count: python={len(py_hits)} site={site['total']}")
    extra = sorted(set(py_ids) - set(site_ids))
    missing = sorted(set(site_ids) - set(py_ids))
    if extra:
        problems.append(f"posting IDs only in Python ({len(extra)}): {extra[:20]}")
    if missing:
        problems.append(f"posting IDs only on site ({len(missing)}): {missing[:20]}")
    if py_no_n != site_no_n:
        problems.append(
            "no-ID job mismatch: "
            f"python-only={sorted(set(py_no_n) - set(site_no_n))[:5]} "
            f"site-only={sorted(set(site_no_n) - set(py_no_n))[:5]}"
        )
    return problems


def main() -> int:
    html_path = ROOT / "data/raw/remotejobdaily/jobs_snapshot.html"
    shards_dir = ROOT / "data/raw/remotejobdaily/shards"

    if not html_path.exists():
        print(f"ERROR: Snapshot not found: {html_path}", file=sys.stderr)
        print("Run 'python scripts/update_jobs.py' first.", file=sys.stderr)
        return 1
    if not shutil.which("node"):
        print("ERROR: node is required to run the site-JS simulator.", file=sys.stderr)
        return 1

    data = load_snapshot(html_path)

    print("=" * 70)
    print("SEARCH PARITY VALIDATION (set-level, vs site-JS simulator)")
    print("=" * 70)
    print(f"Snapshot: {html_path.name}")
    print(f"Total jobs in snapshot: {len(data['jobs']):,}")
    print(f"Shards: {shards_dir}\n")

    try:
        site_results = run_site_simulator(html_path, shards_dir, TEST_QUERIES)
    except (RuntimeError, FileNotFoundError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    site_by_query = {r["query"]: r for r in site_results}
    all_parity = True

    for query in TEST_QUERIES:
        site = site_by_query[query]
        hits = search_jobs(data, shards_dir, query)
        problems = compare_query(query, hits, site)
        status = "PARITY " if not problems else "DIVERGE"
        print(f"[{status}] {query!r}: python={len(hits)} site={site['total']} "
              f"terms={site['terms']}")
        for problem in problems:
            print(f"    - {problem}")
        all_parity &= not problems

    print("=" * 70)
    if all_parity:
        print("RESULT: EXACT PARITY — posting-ID sets identical for all queries.")
        return 0
    print("RESULT: DIVERGENCE DETECTED — see details above.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
