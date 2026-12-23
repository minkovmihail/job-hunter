"""URL builders and search-result parsing for the dev.bg collector.

dev.bg is WordPress + WP Job Manager with server-rendered HTML. The search
URL is ``https://dev.bg/?s=<keyword>&post_type=job_listing`` — the keyword
is the only search parameter (other filters are applied locally, see
filters.py). Pagination uses a ``/page/N/`` prefix; URLs are always built
here, never scraped from the page. Fetching itself lives in
jobhunter.common.http.
"""
from __future__ import annotations

import re
from urllib.parse import quote, urlencode

BASE_URL = "https://dev.bg"


def build_search_url(keyword: str, *, page: int = 1) -> str:
    """Search URL for one keyword, optionally paginated.

    ``s`` is the site's free-text keyword search; ``post_type=job_listing``
    restricts results to jobs. Pages beyond 1 use the ``/page/N/`` prefix.
    """
    query = {"s": keyword, "post_type": "job_listing"}
    path = BASE_URL + "/" if page <= 1 else f"{BASE_URL}/page/{page}/"
    return path + "?" + urlencode(query)


def build_detail_url(slug: str) -> str:
    """Job detail page URL for a dev.bg job slug.

    Slugs come from the listing card's jobads link and are already
    percent-encoded by the site; ``safe="/:"`` preserves the trailing
    slash without double-encoding.
    """
    return f"{BASE_URL}/company/jobads/{quote(slug.strip('/'), safe='/')}/"


def parse_total_results(html: str) -> int | None:
    """Extract the search-results counter ("Намерени са 67 обяви").

    The count is wrapped in ``<span class="one-of-all-heading">`` but the
    regex tolerates any inline markup. Returns None when unparseable
    (e.g. the empty-state page); callers treat it as "unknown total".
    """
    match = re.search(
        r"Намерени са\s*(?:<[^>]+>\s*)*(\d+)\s*(?:<[^>]+>\s*)*обяви",
        html,
    )
    if not match:
        return None
    try:
        return int(match.group(1))
    except (TypeError, ValueError):
        return None