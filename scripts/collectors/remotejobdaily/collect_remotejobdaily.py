from __future__ import annotations

import argparse, json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import _collector_paths  # registers ROOT/src on sys.path
from _collector_paths import ROOT

from remotejobdaily.source import fetch_and_save, extract_dataset, normalize_job, write_json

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
