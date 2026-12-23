"""Post-fetch filtering and keyword matching for jobgether.com.

Jobgether's API keyword search (``keyword=<term>``) matches title,
company, and the offer's job functions (role tags) — the closest
equivalent of the other collectors' skills-aware site searches. The
shared :func:`jobhunter.common.storage.evaluate` only searches title +
company, so ``keyword_matches`` (title + company + skills) is used as
the deterministic include-keyword gate first, and the shared evaluate()'s
``no_include_keyword_match`` reason is dropped when the skills check
contradicts it (a skills-only match must not be rejected).

All other filters.json properties are applied by ``evaluate_jobgether``,
which delegates to the shared evaluate() so all deterministic filters
keep their established behavior:

- locations: every collected offer is Full Remote (API default; hybrid
  offers are unreachable — the API's includeHybrid/hybrid params return
  HTTP 504), so ``location`` is always "Remote" and the configured
  "Remote" entry passes. The offer's geographic string is preserved
  separately (``location_geo`` / ``raw``).
- regions: derived from the location's first geo token (continent), so
  "Europe, European Union, EMEA, Spain" → regions ["Europe"] and the
  configured ["Europe", "Worldwide"] filter works; "Anywhere, United
  States" → ["Worldwide"]. Unrecognized/empty strings → [] (the shared
  filter rejects region-unclassified offers, the conservative behavior).
- seniority: the API's ``experience`` strings ("Senior (5-10 years)",
  "Expert & Leadership (>10 years)", "Mid-level (2-5 years)") are kept
  verbatim; the shared evaluate() skips an empty configured list, so it
  is a no-op unless a non-empty list is configured (in which case every
  job is rejected, which is the correct conservative behavior).
- contract: the API's ``contractType`` ("Full time", "Freelance", ...)
  is kept verbatim; same empty-list no-op semantics.
- minimum_salary_value: the API exposes no numeric salary (salaryRange
  is a free-text string that is usually absent), so ``salary_value``
  stays None and a configured minimum rejects with
  salary_below_minimum_or_unknown (the same conservative behavior the
  shared evaluate() uses for unknown salaries).
- posted_within_days: enforced at crawl time (the API's server-side
  postedWithin window when configured within 1-90 days; otherwise the
  crawl stops at the first stale offer on pages 2+) and re-checked by
  the shared evaluate() so a job that slips through the crawl gate is
  still rejected in the deterministic filter pass.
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

    Returns a list of rejection reasons (empty = passed). Reuses the
    shared pipeline.evaluate() for all deterministic filters; the only
    difference is the include-keyword check, which here also considers
    the job's skills (the API's keyword search covers them). When the
    shared evaluate() reports a keyword miss that keyword_matches()
    contradicts, the keyword reason is dropped (the skills check wins).
    """
    now = now or datetime.now(timezone.utc)

    inc = [str(x).casefold() for x in cfg.get("include_keywords", []) if str(x).strip()]
    if inc and not keyword_matches(job, inc):
        return ["no_include_keyword_match"]

    reasons = _shared_evaluate(job, cfg, now, index_match_ids=None, index_match_urls=None)
    # Drop the shared evaluate()'s include-keyword reason: keyword_matches()
    # above already covered title/company/skills, and the API's search
    # semantics include skills, so a skills-only match must not be rejected.
    return [r for r in reasons if r != "no_include_keyword_match"]
