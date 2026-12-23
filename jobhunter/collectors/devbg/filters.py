"""Post-fetch filtering for dev.bg.

dev.bg exposes only ``s=<keyword>`` as a URL search parameter, so every
other filters.json property is applied locally: include_keywords via
``keyword_matches`` (title + company + skills, matching the site's search
semantics), everything else by delegating to the shared pipeline.evaluate().

Salary/seniority are unknown on this site: minimum_salary_value rejects
with salary_below_minimum_or_unknown, and a non-empty seniority list
rejects every job (conservative by design).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from jobhunter.common.keywords import keyword_matches
from jobhunter.common.storage import evaluate as _shared_evaluate

__all__ = ["evaluate_devbg", "keyword_matches"]


def evaluate_devbg(
    job: dict[str, Any],
    cfg: dict[str, Any],
    now: datetime | None = None,
) -> list[str]:
    """Deterministic filter evaluation for one dev.bg job.

    Returns a list of rejection reasons (empty = passed). Delegates to the
    shared pipeline.evaluate(); the include-keyword check also considers
    skills, so a skills-only match is not rejected.
    """
    now = now or datetime.now(timezone.utc)

    inc = [str(x).casefold() for x in cfg.get("include_keywords", []) if str(x).strip()]
    if inc and not keyword_matches(job, inc):
        return ["no_include_keyword_match"]

    reasons = _shared_evaluate(job, cfg, now, index_match_ids=None, index_match_urls=None)
    # Drop the shared evaluate()'s keyword reason: keyword_matches() above
    # already covered title/company/skills (the site's search semantics).
    return [r for r in reasons if r != "no_include_keyword_match"]
