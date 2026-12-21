"""Shared job-identity helpers."""
from __future__ import annotations

from typing import Any


def job_key(job: dict[str, Any]) -> str:
    """Stable job identifier: source_id with URL fallback."""
    source_id = job.get("source_id")
    if source_id not in (None, ""):
        return f"id:{source_id}"
    url = str(job.get("url") or "").strip()
    if url:
        return f"url:{url.rstrip('/')}"
    return f"title:{job.get('title', '')}|{job.get('company', '')}"
