"""URL builders and API-response parsing for the Jobgether collector.

The HTML site is Cloudflare-protected, so this collector uses the official
public JSON API: ``https://jobgether.com/astroapi/ai/jobs.json``. API
limits (verified live): limit capped at 25, pages 1-10, postedWithin 1-90
days; there is no total counter — hasMore/empty pages end the crawl.
Errors come back as RFC 9457 problem+json. Fetching itself lives in
jobhunter.common.http.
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

    ``page`` is omitted on page 1 to match the site's own request style;
    ``posted_within_days`` is only sent when within the 1-90 range.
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

    ``jobs`` is the raw offer list (per-offer validation lives in
    .parser); ``has_more`` is the API's pagination.hasMore flag. Missing
    keys degrade to empty/False. Raises ValueError when the body is not a
    JSON object; the crawl loop treats that as a malformed page.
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
