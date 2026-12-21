from __future__ import annotations
import argparse, json, sys
from pathlib import Path
from jobhunter.remotejobdaily.source import load_snapshot
from jobhunter.remotejobdaily.search_index import search_jobs
from jobhunter.root import RootError, require_root

try:
    ROOT = require_root()
except RootError as exc:
    print(f"ERROR: {exc}", file=sys.stderr)
    raise SystemExit(1)

p = argparse.ArgumentParser(description="Test RemoteJobDaily's indexed search against a snapshot")
p.add_argument("query")
p.add_argument("--html", type=Path, default=ROOT / "data/raw/remotejobdaily/jobs_snapshot.html")
p.add_argument("--shards", type=Path, default=ROOT / "data/raw/remotejobdaily/shards")
a = p.parse_args()
data = load_snapshot(a.html)
hits = search_jobs(data, a.shards, a.query)
print(json.dumps([{"title":j.get("t"),"company":j.get("e"),"location":j.get("l"),"url":j.get("u"),"posting_id":j.get("n")} for j in hits], ensure_ascii=False, indent=2))
print(f"\n{len(hits)} matching jobs", file=sys.stderr)
