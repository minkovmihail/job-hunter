"""Shared low-level helpers for the stage-2 evaluation pipeline.

JSON I/O, content hashing, timestamps and the stable job identifier.
This is the lowest layer of the package: it imports only the standard
library and never other evalpipeline modules.
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Shared HTTP identity used by both the plain downloader and the
# headless-browser fallback (kept here so browser.py and downloader.py can
# share it without an import cycle).
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 "
    "job-hunter-location-evaluator/0.2 (+personal research)"
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def write_json_atomic(path: Path, payload: Any) -> None:
    """Atomic JSON write: temp file in same directory, then rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)


def load_json(path: Path) -> Any:
    if not path.exists():
        return None
    try:
        with path.open(encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        print(f"WARNING: could not read {path}: {exc}", file=sys.stderr)
        return None


def job_key(job: dict[str, Any]) -> str:
    """Stable job identifier: source_id with URL fallback."""
    source_id = job.get("source_id")
    if source_id not in (None, ""):
        return f"id:{source_id}"
    url = str(job.get("url") or "").strip()
    if url:
        return f"url:{url.rstrip('/')}"
    return f"title:{job.get('title', '')}|{job.get('company', '')}"
