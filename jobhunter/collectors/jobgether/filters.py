"""Post-fetch filtering and keyword matching for jobgether.com.

Jobgether's API keyword search matches title, company, and job functions
(role tags), so ``keyword_matches`` (title + company + skills) is the
include-keyword gate; the shared evaluate()'s keyword reason is dropped
when the skills check contradicts it. All other filters delegate to the
shared evaluate(). Salary/seniority/contract are unknown or verbatim
strings, so the conservative unknown-value rules apply.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from jobhunter.common.keywords import keyword_matches
from jobhunter.common.storage import evaluate as _shared_evaluate

__all__ = ["evaluate_jobgether", "keyword_matches"]


def evaluate_jobgether(
    job: dict[str, Any],
    cfg: dict[str, Any],
    now: datetime | None = None,
) -> list[str]:
    """Deterministic filter evaluation for one jobgether job.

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
    # already covered title/company/skills (the API's search semantics).
    return [r for r in reasons if r != "no_include_keyword_match"]
