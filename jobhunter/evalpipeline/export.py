"""Export evaluated jobs to approved/rejected/review JSON files.

The AI verdict covers three checks (location, language, profile fit). A job
is approved only when all three sub-decisions are "compatible"; it is
rejected when any is "incompatible"; everything else (uncertain, AI error,
missing description) goes to review. Each record carries the full
``location_evaluation`` sub-object plus a human-readable ``decision_reason``
used by the HTML report.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from jobhunter.common.jobs import job_key
from jobhunter.common.json_io import now_iso, write_json

# Check sub-keys in display order (used for reason strings).
_CHECK_KEYS = ("location", "language", "profile_fit")
_CHECK_LABELS = {
    "location": "location",
    "language": "language",
    "profile_fit": "profile",
}


def _decision_reason(ev: dict[str, Any]) -> str:
    """Human-readable summary of the combined verdict for one job.

    For compatible/incompatible: lists only the checks that drove the verdict
    (incompatible ones for a rejection; uncertain ones for an uncertain
    review). For uncertain: lists the uncertain checks. Never invents
    reasoning — only the model's own ``reasoning`` strings are shown.
    """
    decision = ev.get("decision")
    if decision not in ("compatible", "incompatible", "uncertain"):
        return decision or "not evaluated"
    if decision == "compatible":
        return "compatible"
    parts = []
    for key in _CHECK_KEYS:
        sub = ev.get(key)
        if not isinstance(sub, dict):
            continue
        sub_decision = sub.get("decision")
        if decision == "incompatible" and sub_decision != "incompatible":
            continue
        if decision == "uncertain" and sub_decision != "uncertain":
            continue
        label = _CHECK_LABELS[key]
        parts.append(f"{label}: {sub_decision} — {sub.get('reasoning', '')}")
    if not parts:
        return decision
    return "; ".join(parts)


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
            record["decision_reason"] = _decision_reason(ev)
            rejected.append(record)
        else:
            # uncertain, AI error, no description, or not yet evaluated
            record["review_reason"] = (
                ev.get("error") if status == "error"
                else "no successfully downloaded description" if status == "no_description"
                else _decision_reason(ev) if decision else "not evaluated"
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
