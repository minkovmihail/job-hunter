"""Shared posting-date helpers for collectors.

Collectors whose listing cards carry only a coarse date (jsgurujobs'
relative "5 hours ago", dev.bg's year-less "17 дек.") share the same
window-vs-fetch decision logic here: ``needs_detail_fetch`` decides when
the detail page must be consulted, ``estimate_posted_at`` floors
``now - age`` for unambiguously stale jobs. Card-date parsers stay in
each collector's parser module.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable


def needs_detail_fetch(job: dict[str, Any],
                       parse_age: Callable[[str, datetime], float | None],
                       now: datetime | None = None) -> bool:
    """True when a collected job needs a detail-page fetch for its date.

    Fetches when the card date cannot decide the age window: unknown
    date, age under one day, or unparseable text. Stale jobs (age >= 1
    day) skip the fetch; posted_at is estimated instead.

    ``now`` defaults to the real current time; collectors whose parser
    depends on the current date pass their pipeline clock.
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

    Used for jobs unambiguously outside the window (age >= 1 day): floors
    ``now - age`` to midnight UTC so stale jobs get accurate rejection
    reasons without a detail fetch.
    """
    age = parse_age((job.get("posted_text") or "").strip(), now)
    if age is None:
        return None
    estimated = now - timedelta(days=age)
    return estimated.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()