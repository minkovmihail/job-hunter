from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

SOURCE_URL = "https://remotejobdaily.com/jobs#c0r3"
BASE_URL = "https://remotejobdaily.com/"


def fetch_text(url: str, timeout: int = 30) -> str:
    request = Request(url, headers={"User-Agent": "job-hunter/0.1 (+personal research)"})
    with urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


def extract_dataset(html: str) -> dict[str, Any]:
    """Extract the site's embedded `const D = {...};` dataset."""
    match = re.search(r"const\s+D\s*=\s*(\{.*?\})\s*;", html, re.DOTALL)
    if not match:
        raise ValueError("Could not find embedded `const D = {...};` dataset")
    data = json.loads(match.group(1))
    if not isinstance(data.get("jobs"), list):
        raise ValueError("Embedded dataset has no jobs array")
    return data


def fold(value: str) -> str:
    value = unicodedata.normalize("NFD", value.lower())
    return "".join(ch for ch in value if unicodedata.category(ch) != "Mn")


def normalize_job(job: dict[str, Any], dataset: dict[str, Any]) -> dict[str, Any]:
    """Keep source fields while adding stable, readable normalized fields."""
    cats = dataset.get("cats", [])
    regions = dataset.get("regions", [])
    levels = dataset.get("levels", [])
    contracts = dataset.get("contracts", {})
    hours = dataset.get("hours", {})
    category_idx = job.get("c")
    region_idxs = job.get("r") or []
    level_idx = job.get("v")
    return {
        "source": "remotejobdaily",
        "source_id": str(job["n"]) if job.get("n") is not None else None,
        "title": job.get("t", ""),
        "company": job.get("e", ""),
        "url": job.get("u", ""),
        "location": job.get("l", ""),
        "category": cats[category_idx] if isinstance(category_idx, int) and category_idx < len(cats) else None,
        "regions": [regions[i] for i in region_idxs if isinstance(i, int) and i < len(regions)],
        "posted_at": job.get("d"),
        "salary_text": job.get("s"),
        "salary_value": job.get("m"),
        "seniority": levels[level_idx] if isinstance(level_idx, int) and level_idx < len(levels) else None,
        "contract": contracts.get(job.get("y")),
        "languages": job.get("g"),
        "working_hour_regions": [hours[x] for x in (job.get("z") or []) if x in hours],
        "raw": job,
    }


def load_snapshot(html_path: Path) -> dict[str, Any]:
    return extract_dataset(html_path.read_text(encoding="utf-8", errors="replace"))


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def fetch_and_save(out_dir: Path) -> tuple[Path, Path]:
    html = fetch_text(SOURCE_URL)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    html_path = out_dir / f"jobs_{stamp}.html"
    html_path.write_text(html, encoding="utf-8")
    data = extract_dataset(html)
    json_path = out_dir / f"jobs_{stamp}.json"
    write_json(json_path, data)
    return html_path, json_path
