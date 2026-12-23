"""Shared posting-date helpers for collectors.

Collectors whose listing cards carry only a coarse date (jsgurujobs'
relative "5 hours ago", dev.bg's year-less "17 дек.") need the same
window-vs-fetch decision logic:

- :func:`needs_detail_fetch`: True when the card date cannot decide the
  posting-age window, so the exact date must be resolved from the detail
  page.
- :func:`estimate_posted_at`: floor ``now - age`` to midnight UTC for
  unambiguously stale jobs, producing an accurate rejection reason
  (outside_posting_age_window) without a detail fetch.

The card-date parsers themselves stay in each collector's parser module
(``parse_relative_age_days`` / ``parse_listing_date``); collectors pass
the parsed age in days.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable


def needs_detail_fetch(job: dict[str, Any],
                       parse_age: Callable[[str, datetime], float | None],
                       now: datetime | None = None) -> bool:
    """True when a collected job needs a detail-page fetch for its date.

    The listing card only has a coarse date. A job is fetched when the
    card date cannot decide the age window:

    - posted_at is still None and no card date text exists → unknown date;
    - the card date is under one day old → the exact date could fall
      inside or outside the window;
    - the card date is unparseable.

    Unambiguously stale jobs (age >= 1 day) skip the fetch; their
    posted_at is estimated instead (accurate enough to produce an
    outside_posting_age_window rejection).

    ``now`` defaults to the real current time; collectors whose card-date
    parser depends on the current date (dev.bg's year-less dates) pass
    their pipeline clock so the decision stays deterministic.
    """
    now = now or datetime.now(timezone.utc)
    if job.get("posted_at"):
        return False
    posted_text = (job.get("posted_text") or "").strip()
    if not posted_text:
        return True
    age = parse_age(posted_text, now)
    if age is None:
        return True
    return age < 1.0


def estimate_posted_at(job: dict[str, Any], now: datetime,
                       parse_age: Callable[[str, datetime], float | None]) -> str | None:
    """Estimate an ISO posted_at from the card's date text.

    Used for jobs whose age is unambiguously outside the window (age >=
    1 day): rather than fetching every stale job's detail page, we
    estimate ``now - age`` (floored to the day, matching the date-only
    detail dates). The estimate is only used for accurate rejection
    reasons; exact dates are still fetched for ambiguous jobs via
    needs_detail_fetch.
    """
    age = parse_age((job.get("posted_text") or "").strip(), now)
    if age is None:
        return None
    estimated = now - timedelta(days=age)
    return estimated.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()