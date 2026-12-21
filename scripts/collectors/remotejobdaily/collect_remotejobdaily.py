from __future__ import annotations

import argparse, json, sys
from pathlib import Path

from jobhunter.common.json_io import write_json
from jobhunter.common.storage import ingest, export_shortlist, evaluate
from jobhunter.remotejobdaily.search_index import matching_job_keys
from jobhunter.remotejobdaily.source import fetch_and_save, extract_dataset, normalize_job
from jobhunter.root import RootError, require_root

try:
    ROOT = require_root()
except RootError as exc:
    print(f"ERROR: {exc}", file=sys.stderr)
    raise SystemExit(1)

p = argparse.ArgumentParser(description="Collect and normalize RemoteJobDaily jobs")
p.add_argument("--html", type=Path, help="Use a saved HTML snapshot instead of fetching the site")
p.add_argument("--out", type=Path, default=ROOT / "data/processed/jobs.json")
p.add_argument("--raw-dir", type=Path, default=ROOT / "data/raw/remotejobdaily")
a = p.parse_args()
if a.html:
    html_path = a.html
    data = extract_dataset(html_path.read_text(encoding="utf-8", errors="replace"))
else:
    _, json_path = fetch_and_save(a.raw_dir)
    data = json.loads(json_path.read_text(encoding="utf-8"))
normalized = [normalize_job(job, data) for job in data["jobs"]]
write_json(a.out, {"source": "remotejobdaily", "snapshot_day": data.get("day"), "count": len(normalized), "jobs": normalized})
print(f"Saved {len(normalized)} jobs to {a.out}")
