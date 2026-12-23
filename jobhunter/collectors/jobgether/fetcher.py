"""URL builders and API-response parsing for the Jobgether collector.

Site-specific behavior (verified against the live API; see parser.py for
the per-offer rules):

- The HTML search page (https://jobgether.com/search-offers?keyword=...)
  is behind a Cloudflare challenge (HTTP 403 for direct fetches), so this
  collector uses the site's official public JSON API instead:
  ``https://jobgether.com/astroapi/ai/jobs.json`` (robots.txt allows it;
  documented at https://jobgether.com/developers). The JSON endpoint is
  served by the same handler as /api/v1/jobs.
- API parameters used by this collector:
    keyword         free-text search; empty/omitted means all offers
    limit           results per page, 1-25 (server hard-caps at 25)
    page            1-10 (server returns HTTP 400 "The last page is 10.")
    sort            "date" = newest-first; "relevance" is the default
    postedWithin    server-side age filter, 1-90 days (0/91 → HTTP 400)
- ``includeHybrid`` / ``remoteType=hybrid`` consistently return HTTP 504
  (server-side timeout), so the collector never sends them; the API
  default is Full-Remote-only (per user decision).
- The response is ``{"jobs": [...], "pagination": {"page", "limit",
  "hasMore"}}`` — there is NO total counter; ``hasMore`` (False on the
  last page) and the empty-page state end the crawl.
- Errors come back as RFC 9457 problem+json (``invalid_parameter`` for
  out-of-range params, e.g. page>10); the shared fetch layer classifies
  400 responses as permanent failures and raises FetchError.

Fetching itself (retries, throttling, error classification) lives in
:mod:`jobhunter.common.http`; this module only builds URLs and parses
the API envelope.
"""
from __future__ import annotations

import json
from urllib.parse import urlencode

BASE_URL = "https://jobgether.com"
API_URL = BASE_URL + "/astroapi/ai/jobs.json"

# Server-enforced API limits (verified against the live site): limit is
# capped at 25 per request, pages 1-10 exist, postedWithin is 1-90 days.
MAX_LIMIT = 25
MAX_PAGES = 10
MIN_POSTED_WITHIN = 1
MAX_POSTED_WITHIN = 90


def build_search_url(
    keyword: str,
    *,
    page: int = 1,
    posted_within_days: int | None = None,
) -> str:
    """API URL for one keyword search, newest-first, optionally windowed.

    ``keyword`` is URL-encoded (``quote_via=quote_plus`` handles the
    spaces in multi-word keywords). ``page`` is omitted on page 1 to
    match the site's own request style. ``posted_within_days`` is only
    sent when within the API's supported 1-90 range (the collector
    passes it for exactly that case; the range check keeps the builder
    honest for future callers).
    """
    params: dict[str, str | int] = {
        "keyword": keyword,
        "limit": MAX_LIMIT,
        "sort": "date",
    }
    if page > 1:
        params["page"] = page
    if posted_within_days is not None and \
            MIN_POSTED_WITHIN <= int(posted_within_days) <= MAX_POSTED_WITHIN:
        params["postedWithin"] = int(posted_within_days)
    return API_URL + "?" + urlencode(params)


def parse_page(text: str) -> dict[str, object]:
    """Parse one API response envelope into ``{"jobs", "has_more"}``.

    ``jobs`` is the raw list of offer dicts (per-offer validation lives in
    :mod:`.parser`); ``has_more`` is the API's ``pagination.hasMore`` flag
    (False on the last page). Missing keys degrade to empty/False — the
    crawl loop treats those as "no more pages".

    Raises ValueError when the body is not a JSON object (an empty body,
    an HTML error page, or a JSON array/scalar); the collector's crawl
    loop treats that as a malformed page and ends the crawl with a
    warning.
    """
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"API response is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("API response is not a JSON object")
    jobs = data.get("jobs")
    if not isinstance(jobs, list):
        raise ValueError("API response has no 'jobs' list")
    pagination = data.get("pagination")
    has_more = False
    if isinstance(pagination, dict):
        has_more = bool(pagination.get("hasMore", False))
    return {"jobs": jobs, "has_more": has_more}
