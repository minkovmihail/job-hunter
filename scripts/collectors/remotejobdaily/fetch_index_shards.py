from __future__ import annotations

import argparse, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import _collector_paths  # registers ROOT/src on sys.path
from _collector_paths import ROOT

from remotejobdaily.source import fetch_text
from remotejobdaily.search_index import query_tokens, shard_name

p = argparse.ArgumentParser(description="Download RemoteJobDaily search-index shards for query terms")
p.add_argument("query", help="Search query whose word-index shards should be downloaded")
p.add_argument("--out", type=Path, default=ROOT / "data/raw/remotejobdaily/shards")
a = p.parse_args()
a.out.mkdir(parents=True, exist_ok=True)
# One-character tokens never use the index (site wordHits() returns empty), so no shard is needed.
names = sorted({shard_name(token) for token in query_tokens(a.query) if len(token) >= 2})
for name in names:
    path = a.out / f"{name}.json"
    if path.exists():
        print(f"cached {path.name}")
        continue
    url = f"https://remotejobdaily.com/s/{name}.json"
    try:
        body = fetch_text(url)
        if not body.lstrip().startswith("{"):
            raise ValueError("response was not a JSON object")
        path.write_text(body, encoding="utf-8")
        print(f"saved {path}")
    except Exception as exc:
        print(f"failed {url}: {exc}", file=sys.stderr)
        raise SystemExit(1)
