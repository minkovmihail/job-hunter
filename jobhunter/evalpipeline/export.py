"""Export evaluated jobs to approved/rejected/review JSON files."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from jobhunter.common.jobs import job_key
from jobhunter.common.json_io import now_iso, write_json


def export_decisions(jobs: list[dict[str, Any]],
                     descriptions: dict[str, dict[str, Any]],
                     evaluations: dict[str, dict[str, Any]],
                     out_dir: Path) -> dict[str, Path]:
    approved, rejected, review = [], [], []
    for job in jobs:
        key = job_key(job)
        desc = descriptions.get(key)
        ev = evaluations.get(key)
        record = dict(job)
        if desc and desc.get("download_status") in ("success", "cached"):
            record["description_text"] = desc.get("description_text")
            record["content_hash"] = desc.get("content_hash")
            record["final_url"] = desc.get("final_url")
        if ev:
            record["location_evaluation"] = {
                k: v for k, v in ev.items()
                if k not in ("job_key", "source_id", "title", "company", "url")
            }

        decision = ev.get("decision") if ev else None
        status = ev.get("status") if ev else None
        if status == "evaluated" and decision == "compatible":
            approved.append(record)
        elif status == "evaluated" and decision == "incompatible":
            rejected.append(record)
        else:
            # uncertain, AI error, no description, or not yet evaluated
            record["review_reason"] = (
                ev.get("error") if status == "error"
                else "no successfully downloaded description" if status == "no_description"
                else decision or "not evaluated"
            )
            review.append(record)

    paths = {
        "approved": out_dir / "location_approved.json",
        "rejected": out_dir / "location_rejected.json",
        "review": out_dir / "location_review.json",
    }
    for name, items in (("approved", approved), ("rejected", rejected), ("review", review)):
        write_json(paths[name], {
            "source": "remotejobdaily",
            "generated_at": now_iso(),
            "count": len(items),
            "jobs": items,
        })
    return paths
