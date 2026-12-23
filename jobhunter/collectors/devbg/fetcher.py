"""URL builders and search-result parsing for the dev.bg collector.

Site-specific behavior (verified by manual exploration of the live site):

- dev.bg is WordPress + WP Job Manager; the search page is fully
  server-rendered HTML. The search URL is
  ``https://dev.bg/?s=<keyword>&post_type=job_listing`` — the keyword is
  the ONLY search parameter (all other filters are applied locally after
  fetching, see filters.py).
- Pagination is ``https://dev.bg/page/N/?s=<keyword>&post_type=job_listing``
  (20 cards per page). The page renders a results counter
  ``Намерени са <span class="one-of-all-heading"> 67 </span> обяви`` which
  is parsed by :func:`parse_total_results`; the ``rel="next"`` link uses
  ``&#038;`` entity encoding and the page-nav anchors carry a
  ``#038;post_type=job_listing`` artifact, so URLs are always built here,
  never scraped from the page.
- Pages beyond the last render a "Няма резултати" empty state with zero
  cards and no counter.

Fetching itself (retries, throttling, error classification) lives in
:mod:`jobhunter.common.http`; this module only builds URLs and parses
search-result pages.
"""
from __future__ import annotations

import re
from urllib.parse import quote, urlencode

BASE_URL = "https://dev.bg"


def build_search_url(keyword: str, *, page: int = 1) -> str:
    """Search URL for one keyword, optionally paginated.

    ``s`` is the site's free-text keyword search (the only search
    parameter); ``post_type=job_listing`` restricts results to jobs.
    Pages beyond 1 use the ``/page/N/`` path prefix.
    """
    query = {"s": keyword, "post_type": "job_listing"}
    path = BASE_URL + "/" if page <= 1 else f"{BASE_URL}/page/{page}/"
    return path + "?" + urlencode(query)


def build_detail_url(slug: str) -> str:
    """Job detail page URL for a dev.bg job slug.

    Slugs come from the listing card's jobads link
    (``https://dev.bg/company/jobads/<slug>/``) and are already
    percent-encoded by the site; ``safe="/:"`` preserves the trailing
    slash without double-encoding.
    """
    return f"{BASE_URL}/company/jobads/{quote(slug.strip('/'), safe='/')}/"


def parse_total_results(html: str) -> int | None:
    """Extract the search-results counter ("Намерени са 67 обяви").

    The count is wrapped in ``<span class="one-of-all-heading"> 67 </span>``
    but the regex tolerates any inline markup around it. Returns None when
    the counter cannot be parsed (e.g. the empty-state page); callers treat
    None as "unknown total" and rely on the empty-page stop condition.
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