"""HTTP fetch layer for the jsgurujobs.com collector.

Site-specific behavior (verified by manual exploration):

- jsgurujobs.com is a Laravel/Blade app; the ``/jobs`` page is fully
  server-rendered HTML (no JSON API endpoint was found, and
  ``Accept: application/json`` requests still return HTML).
- Listing requests need no session/CSRF token: plain GETs with the shared
  ``job-hunter`` user agent return 200.
- Pagination is ``?page=N`` (10 jobs per page). The paginator renders
  ``Showing 1 to 10 of 62 results``; pages beyond the last render the
  "No jobs found" empty state with zero cards.
- robots.txt disallows search/paginated listing pages for crawlers. This
  collector is a personal-research tool (same stance as the remotejobdaily
  collector) and sends the shared ``job-hunter/0.1 (+personal research)``
  user agent.

Error handling:

- Network/HTTP failures are retried 3 times with exponential backoff
  (1s, 2s, 4s). A small constant delay between requests (throttling) keeps
  the load on the site low.
"""
from __future__ import annotations

import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE_URL = "https://jsgurujobs.com"
JOBS_URL = BASE_URL + "/jobs"

USER_AGENT = "job-hunter/0.1 (+personal research)"

# Minimum delay between consecutive HTTP requests (rate limiting).
REQUEST_DELAY_SECONDS = 1.0
# Retry schedule: 3 attempts, exponential backoff between them.
MAX_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 1.0
TIMEOUT_SECONDS = 30


class FetchError(RuntimeError):
    """Raised when a page could not be fetched after all retries."""


_last_request_at = 0.0


def _throttle() -> None:
    """Sleep so consecutive requests are at least REQUEST_DELAY_SECONDS apart."""
    global _last_request_at
    wait = REQUEST_DELAY_SECONDS - (time.monotonic() - _last_request_at)
    if wait > 0:
        time.sleep(wait)
    _last_request_at = time.monotonic()


def fetch_text(url: str, *, timeout: int = TIMEOUT_SECONDS) -> str:
    """Fetch ``url`` as text, retrying transient failures with backoff.

    Raises FetchError after MAX_ATTEMPTS failed attempts so callers can
    decide whether the failure is fatal.
    """
    last_exc: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        _throttle()
        request = Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urlopen(request, timeout=timeout) as response:
                return response.read().decode("utf-8", errors="replace")
        except (HTTPError, URLError, OSError, ValueError) as exc:
            last_exc = exc
            if attempt < MAX_ATTEMPTS:
                delay = BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))
                print(
                    f"WARNING: fetch attempt {attempt}/{MAX_ATTEMPTS} failed "
                    f"({exc}); retrying in {delay:.0f}s: {url}",
                    flush=True,
                )
                time.sleep(delay)
    raise FetchError(f"Failed to fetch {url} after {MAX_ATTEMPTS} attempts: {last_exc}")


def build_listing_url(params: dict[str, str]) -> str:
    """Build a /jobs listing URL from URL parameters.

    Only non-empty values are included (the site treats missing and empty
    params alike, e.g. ``country=`` means "All countries").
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

    ``search`` is the site's free-text filter (matches title, company,
    skills, and description text). ``work_mode``/``remote_region`` are
    fixed to the example-URL values (remote, worldwide); other site
    filters (country, type) are not part of filters.json and stay unset.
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

    Returns None when the total cannot be parsed (e.g. an unexpected page
    layout); callers treat None as "unknown total" and rely on the
    old-card / empty-page stop conditions instead.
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
