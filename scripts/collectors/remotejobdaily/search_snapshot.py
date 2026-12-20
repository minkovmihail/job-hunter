from __future__ import annotations
import argparse, json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import _collector_paths  # registers ROOT/src on sys.path
from _collector_paths import ROOT
from remotejobdaily.source import load_snapshot
from remotejobdaily.search_index import search_jobs
p = argparse.ArgumentParser(description="Test RemoteJobDaily's indexed search against a snapshot")
p.add_argument("query")
p.add_argument("--html", type=Path, default=ROOT / "data/raw/remotejobdaily/jobs_snapshot.html")
p.add_argument("--shards", type=Path, default=ROOT / "data/raw/remotejobdaily/shards")
a = p.parse_args()
data = load_snapshot(a.html)
hits = search_jobs(data, a.shards, a.query)
print(json.dumps([{"title":j.get("t"),"company":j.get("e"),"location":j.get("l"),"url":j.get("u"),"posting_id":j.get("n")} for j in hits], ensure_ascii=False, indent=2))
print(f"\n{len(hits)} matching jobs", file=sys.stderr)
