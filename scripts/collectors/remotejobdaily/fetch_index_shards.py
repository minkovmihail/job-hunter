from __future__ import annotations

import argparse, sys
from pathlib import Path

from jobhunter.common.http import DomainThrottle, fetch_text
from jobhunter.remotejobdaily.search_index import query_tokens, shard_name
from jobhunter.root import RootError, require_root

try:
    ROOT = require_root()
except RootError as exc:
    print(f"ERROR: {exc}", file=sys.stderr)
    raise SystemExit(1)

p = argparse.ArgumentParser(description="Download RemoteJobDaily search-index shards for query terms")
p.add_argument("query", help="Search query whose word-index shards should be downloaded")
p.add_argument("--out", type=Path, default=ROOT / "data/raw/remotejobdaily/shards")
a = p.parse_args()
throttle = DomainThrottle(min_interval=1.0)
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
        body = fetch_text(url, throttle=throttle)
        if not body.lstrip().startswith("{"):
            raise ValueError("response was not a JSON object")
        path.write_text(body, encoding="utf-8")
        print(f"saved {path}")
    except Exception as exc:
        print(f"failed {url}: {exc}", file=sys.stderr)
        raise SystemExit(1)
