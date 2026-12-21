"""Post-fetch filtering and keyword matching for jsgurujobs.com.

jsgurujobs exposes only a handful of URL parameters (search, country,
work_mode, remote_region, type, page), so most filters.json properties
have no URL equivalent and must be applied locally after fetching:

- include_keywords: sent as ``search=<keyword>`` (one request per keyword,
  OR logic across keywords). The site's free-text search matches title,
  company, skills, and description text — the closest equivalent of the
  remotejobdaily search-index matching. ``keyword_matches`` reproduces
  that semantics locally (title + company + skills) as the deterministic
  include-keyword gate; the shared pipeline.evaluate() cannot be used for
  this because it only searches title + company.
- locations / regions / categories / contract_types / seniority /
  minimum_salary_value / exclude_companies / exclude_keywords /
  posted_within_days: applied locally by ``evaluate_jsgurujobs``, which
  delegates to the shared pipeline.evaluate() so all deterministic filters
  keep their established behavior.
- posted_within_days: enforced at crawl time (pagination stops at the
  first card older than the window) and re-checked by the shared
  evaluate() so a job that slips through the crawl gate is still rejected
  in the deterministic filter pass.

Salary: the site only shows free-text salaries ("up to 35,000 PLN",
"$120,000–170,000"); no numeric value is ever extracted, so
``minimum_salary_value`` rejects with ``salary_below_minimum_or_unknown``
(the same conservative behavior the shared evaluate() uses for unknown
salaries). seniority is likewise unknown on this site; the shared
evaluate() skips empty allowed lists, so it is a no-op unless a non-empty
seniority list is configured (in which case every job is rejected, which
is the correct conservative behavior).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from jobhunter.common.storage import evaluate as _shared_evaluate


def keyword_matches(job: dict[str, Any], keywords: list[str]) -> bool:
    """True when any configured keyword appears in title/company/skills.

    Mirrors the site's own search semantics (free text over title,
    company, skills, description). Used as the deterministic include-keyword
    gate in evaluate_jsgurujobs so jobs collected via a keyword search are
    not rejected just because the shared evaluate() only looks at title +
    company.
    """
    hay = " ".join(
        str(job.get(k) or "") for k in ("title", "company")
    ).casefold()
    skills = " ".join(str(s) for s in job.get("skills") or []).casefold()
    for keyword in keywords:
        needle = str(keyword).strip().casefold()
        if needle and (needle in hay or needle in skills):
            return True
    return False


def evaluate_jsgurujobs(
    job: dict[str, Any],
    cfg: dict[str, Any],
    now: datetime | None = None,
) -> list[str]:
    """Deterministic filter evaluation for one jsgurujobs job.

    Returns a list of rejection reasons (empty = passed). Reuses the
    shared pipeline.evaluate() for all deterministic filters; the only
    difference is the include-keyword check, which here also considers
    the job's skills (the site's search covers them). When the shared
    evaluate() reports a keyword miss that keyword_matches() contradicts,
    the keyword reason is dropped (the skills check wins).
    """
    now = now or datetime.now(timezone.utc)

    inc = [str(x).casefold() for x in cfg.get("include_keywords", []) if str(x).strip()]
    if inc and not keyword_matches(job, inc):
        return ["no_include_keyword_match"]

    reasons = _shared_evaluate(job, cfg, now, index_match_ids=None, index_match_urls=None)
    # Drop the shared evaluate()'s include-keyword reason: keyword_matches()
    # above already covered title/company/skills, and the site's search
    # semantics include skills/description, so a skills-only match must
    # not be rejected.
    return [r for r in reasons if r != "no_include_keyword_match"]
