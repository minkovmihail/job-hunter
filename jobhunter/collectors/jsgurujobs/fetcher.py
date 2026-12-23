"""URL builders and listing parsing for the jsgurujobs.com collector.

jsgurujobs.com is a Laravel/Blade app; the /jobs page is server-rendered
HTML (no JSON API). Listing requests need no session/CSRF token.
Pagination is ?page=N (10 jobs per page); the paginator renders "Showing
1 to 10 of 62 results". Fetching itself lives in jobhunter.common.http.
"""
from __future__ import annotations

import re
from urllib.parse import urlencode

BASE_URL = "https://jsgurujobs.com"
JOBS_URL = BASE_URL + "/jobs"


def build_listing_url(params: dict[str, str]) -> str:
    """Build a /jobs listing URL from URL parameters.

    Only non-empty values are included (the site treats missing and empty
    params alike).
    """
    query = {k: v for k, v in params.items() if v not in (None, "")}
    return JOBS_URL + ("?" + urlencode(query) if query else "")


def build_search_url(
    keyword: str,
    *,
    work_mode: str = "remote",
    remote_region: str = "worldwide",
    page: int = 1,
) -> str:
    """Listing URL for one keyword search, optionally paginated.

    ``search`` is the site's free-text filter; ``work_mode``/
    ``remote_region`` are fixed to the example-URL values (remote,
    worldwide); other site filters stay unset.
    """
    params = {
        "search": keyword,
        "work_mode": work_mode,
        "remote_region": remote_region,
    }
    if page > 1:
        params["page"] = str(page)
    return build_listing_url(params)


def build_detail_url(job_id: str) -> str:
    """Job detail page URL for a numeric jsgurujobs job id."""
    return f"{BASE_URL}/jobs/{job_id}"


def parse_total_results(html: str) -> int | None:
    """Extract the paginator total ("Showing 1 to 10 of 62 results").

    Returns None when unparseable; callers treat None as "unknown total"
    and rely on the old-card / empty-page stop conditions instead.
    """
    match = re.search(
        r'Showing\s*(?:<[^>]+>\s*)*(\d+)\s*(?:<[^>]+>\s*)*(?:to\s*(?:<[^>]+>\s*)*)?'
        r'(\d+)\s*(?:<[^>]+>\s*)*of\s*(?:<[^>]+>\s*)*(\d+)\s*(?:<[^>]+>\s*)*results',
        html,
        re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return None
    try:
        return int(match.group(3))
    except (TypeError, ValueError):
        return None
