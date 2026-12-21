"""Shared HTTP fetch primitive for the job-hunter pipeline.

The ONE fetch implementation every collector and the stage-2 evaluator use:

- retries temporary failures (429/5xx/timeouts/network) with jittered
  exponential backoff; an explicit ``Retry-After`` header wins (capped)
- never retries or circumvents permanent failures (401/403/404/410)
- per-domain politeness via :class:`DomainThrottle` (concurrency cap +
  minimum interval between requests)
- an overall deadline enforced by shrinking the per-read timeout
- charset decoding: Content-Type -> HTML meta charset -> utf-8/replace
- honest browser-style identification via the shared :data:`USER_AGENT`

``fetch_text`` is the public primitive (returns the decoded body);
``fetch_response`` additionally reports status/content-type/final-URL for
callers that need the full response metadata.
"""
from __future__ import annotations

import random
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from typing import Any, Callable, NamedTuple

# Shared HTTP identity used by every fetcher, the headless-browser fallback
# and the collectors. Single source of truth; do not fork per site.
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 "
    "job-hunter-location-evaluator/0.2 (+personal research)"
)

# Browser-style headers; the tool identifies itself honestly in the UA suffix
# instead of trying to pass as a human browser.
REQUEST_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "identity",
    "Connection": "close",
    "Upgrade-Insecure-Requests": "1",
}

# (connect timeout, total read deadline). The deadline is enforced across
# retries of a single read by passing an adjusted per-read timeout.
DOWNLOAD_CONNECT_TIMEOUT = 15
DOWNLOAD_TOTAL_TIMEOUT = 45
MAX_RETRIES = 3  # retries on TOP of the first attempt, for temporary errors only
RETRY_BACKOFF_BASE = 1.0  # seconds; exponential base, jittered per attempt
RETRY_BACKOFF_CAP = 30.0
RETRY_AFTER_CAP = 120.0  # never wait longer than this for a Retry-After header
PER_DOMAIN_WORKERS = 2


class FetchError(RuntimeError):
    """Raised when a page could not be fetched (after all retries).

    Carries the full diagnostics of the failed attempt: ``url``, ``kind``
    (error-classification vocabulary, same as the stage-2 report's
    ``error_kind``), ``http_status``, ``retries``, ``retry_after`` and
    ``final_url``.
    """

    def __init__(self, message: str, *, url: str, kind: str,
                 http_status: int | None = None, retries: int = 0,
                 retry_after: float | None = None,
                 final_url: str | None = None):
        super().__init__(message)
        self.url = url
        self.kind = kind
        self.http_status = http_status
        self.retries = retries
        self.retry_after = retry_after
        self.final_url = final_url


class FetchResult(NamedTuple):
    """Successful fetch outcome: decoded body plus response metadata.

    ``retries`` counts the temporary failures (429/5xx/timeouts/network)
    that were retried before the successful attempt — it stays non-zero
    when a retry eventually succeeds.
    """

    text: str
    status: int
    content_type: str
    final_url: str
    retries: int
    retry_after: float | None


class DomainThrottle:
    """Per-domain concurrency limiting + polite delay between requests."""

    def __init__(self, max_workers_per_domain: int = PER_DOMAIN_WORKERS,
                 min_interval: float = 0.5):
        self._semaphores: dict[str, threading.Semaphore] = {}
        self._lock = threading.Lock()
        self._last_request: dict[str, float] = {}
        self._max = max(1, max_workers_per_domain)
        self._min_interval = min_interval

    def _get(self, domain: str) -> threading.Semaphore:
        with self._lock:
            sem = self._semaphores.get(domain)
            if sem is None:
                sem = threading.Semaphore(self._max)
                self._semaphores[domain] = sem
            return sem

    def acquire(self, domain: str) -> None:
        sem = self._get(domain)
        sem.acquire()
        with self._lock:
            last = self._last_request.get(domain, 0.0)
            wait = self._min_interval - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
            self._last_request[domain] = time.monotonic()

    def release(self, domain: str) -> None:
        self._get(domain).release()


def decode_response_body(resp_bytes: bytes, content_type: str) -> str:
    """Decode bytes honoring charset in Content-Type, then HTML meta charset."""
    charset = None
    m = re.search(r"charset=([\w-]+)", content_type or "", re.IGNORECASE)
    if m:
        charset = m.group(1)
    text = None
    if charset:
        try:
            text = resp_bytes.decode(charset, errors="strict")
        except (LookupError, UnicodeDecodeError):
            text = None
    if text is None:
        # Look for an HTML meta charset declaration.
        head = resp_bytes[:4096]
        m = re.search(rb'charset=["\']?([\w-]+)', head, re.IGNORECASE)
        if m:
            try:
                text = resp_bytes.decode(m.group(1).decode("ascii"), errors="strict")
            except (LookupError, UnicodeDecodeError):
                text = None
    if text is None:
        text = resp_bytes.decode("utf-8", errors="replace")
    return text


# ---------------------------------------------------------------------------
# Error classification
# ---------------------------------------------------------------------------

# Failures that will not fix themselves: do not re-download on later runs
# (unless --refresh is given). Temporary failures ARE retried on later runs.
PERMANENT_FAILURE_KINDS = frozenset({
    "http_401", "http_403", "http_404", "http_410",
})


def _classify_http_status(status: int) -> str:
    if status in (401, 403, 404, 410):
        return f"http_{status}"
    if status == 429:
        return "http_429"
    if 500 <= status < 600:
        return "http_5xx"
    return "http_4xx"


def _parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header (delta-seconds or HTTP date) into seconds,
    capped at RETRY_AFTER_CAP. Returns None when absent/unparseable."""
    if not value:
        return None
    value = value.strip()
    try:
        seconds = float(value)
        return max(0.0, min(seconds, RETRY_AFTER_CAP))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    delta = (when - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, min(delta, RETRY_AFTER_CAP))


def _backoff_delay(attempt: int, retry_after: float | None) -> float:
    """Exponential backoff with jitter; an explicit Retry-After wins."""
    if retry_after is not None:
        return retry_after
    delay = RETRY_BACKOFF_BASE * (2 ** attempt)
    delay = min(delay, RETRY_BACKOFF_CAP)
    return delay + random.uniform(0, min(1.0, delay / 2))


def fetch_response(url: str, *, timeout: int = DOWNLOAD_CONNECT_TIMEOUT,
                   total_timeout: int = DOWNLOAD_TOTAL_TIMEOUT,
                   throttle: DomainThrottle | None = None,
                   opener: Callable[..., Any] | None = None,
                   headers: dict[str, str] | None = None) -> FetchResult:
    """Fetch ``url`` and return the decoded body plus response metadata.

    The single fetch primitive shared by every collector and the stage-2
    evaluator. Raises :class:`FetchError` (with full diagnostics) on any
    failure; never returns an error result.

    Retry policy:
    - Temporary failures (429, 5xx, timeouts, connection errors) are retried
      up to MAX_RETRIES times with exponential backoff + jitter; an explicit
      Retry-After header on 429/5xx responses is honored (capped).
    - Permanent failures (401/403/404/410 and other 4xx) are never retried
      and never circumvented.
    - ``throttle`` (optional) applies per-domain concurrency limiting and a
      minimum delay between requests to the same domain.
    - ``total_timeout`` is the overall deadline; the per-read timeout
      shrinks as the budget runs down.
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise FetchError(
            f"invalid URL: {url!r}",
            url=url, kind="invalid_url", retries=0,
        )

    opener = opener or urllib.request.urlopen
    send_headers = dict(headers) if headers is not None else dict(REQUEST_HEADERS)
    domain = parsed.netloc.lower()
    deadline = time.monotonic() + total_timeout
    last_exc: Exception | None = None
    last_kind = "network"
    retries = 0

    for attempt in range(MAX_RETRIES + 1):
        if throttle is not None:
            throttle.acquire(domain)
        try:
            req = urllib.request.Request(url, headers=dict(send_headers))
            # Per-read timeout shrinks as the overall budget runs down.
            remaining = deadline - time.monotonic()
            read_timeout = max(1.0, min(float(timeout), remaining))
            try:
                with opener(req, timeout=read_timeout) as resp:
                    status = getattr(resp, "status", None) or resp.getcode()
                    body = resp.read()
                    content_type = ""
                    retry_after = None
                    resp_headers = getattr(resp, "headers", None)
                    if resp_headers is not None:
                        content_type = resp_headers.get("Content-Type", "") or ""
                        retry_after = _parse_retry_after(resp_headers.get("Retry-After"))
                    final_url = resp.geturl() if hasattr(resp, "geturl") else url
                status = int(status) if status else 200
                if status >= 400:
                    kind = _classify_http_status(status)
                    last_kind = kind
                    if kind in ("http_429", "http_5xx") and attempt < MAX_RETRIES:
                        retries += 1
                        time.sleep(_backoff_delay(attempt, retry_after))
                        continue
                    # Permanent client error (or retries exhausted): report,
                    # do not retry, do not circumvent.
                    raise FetchError(
                        f"HTTP {status} for {url} after {attempt + 1} attempt(s)",
                        url=url, kind=kind, http_status=status,
                        retries=attempt, retry_after=retry_after,
                        final_url=final_url,
                    )
                return FetchResult(
                    text=decode_response_body(body, content_type),
                    status=status,
                    content_type=content_type,
                    final_url=final_url,
                    retries=retries,
                    retry_after=retry_after,
                )
            except urllib.error.HTTPError as exc:
                resp_headers = exc.headers
                retry_after = _parse_retry_after(
                    resp_headers.get("Retry-After") if resp_headers else None)
                kind = _classify_http_status(exc.code)
                last_kind = kind
                if kind in ("http_429", "http_5xx") and attempt < MAX_RETRIES:
                    retries += 1
                    time.sleep(_backoff_delay(attempt, retry_after))
                    continue
                raise FetchError(
                    f"HTTP {exc.code} for {url} after {attempt + 1} attempt(s)",
                    url=url, kind=kind, http_status=exc.code,
                    retries=attempt, retry_after=retry_after, final_url=url,
                ) from exc
            except (TimeoutError, socket.timeout) as exc:
                last_exc = exc
                last_kind = "timeout"
                if attempt < MAX_RETRIES and time.monotonic() < deadline:
                    retries += 1
                    time.sleep(_backoff_delay(attempt, None))
                    continue
                break
            except (urllib.error.URLError, OSError, ValueError, HTTPException) as exc:
                last_exc = exc
                reason = getattr(exc, "reason", exc)
                if isinstance(reason, (TimeoutError, socket.timeout)):
                    last_kind = "timeout"
                else:
                    last_kind = "network"
                if attempt < MAX_RETRIES and time.monotonic() < deadline:
                    retries += 1
                    time.sleep(_backoff_delay(attempt, None))
                    continue
                break
        finally:
            if throttle is not None:
                throttle.release(domain)

    # Retries exhausted (or deadline reached) on a temporary failure.
    cause = (
        f"{type(last_exc).__name__}: {last_exc}"
        if last_exc is not None else "request failed"
    )
    raise FetchError(
        f"{cause} for {url} after {retries + 1} attempt(s)",
        url=url, kind=last_kind, retries=retries, final_url=None,
    ) from last_exc


def fetch_text(url: str, *, timeout: int = DOWNLOAD_CONNECT_TIMEOUT,
               total_timeout: int = DOWNLOAD_TOTAL_TIMEOUT,
               throttle: DomainThrottle | None = None,
               opener: Callable[..., Any] | None = None,
               headers: dict[str, str] | None = None) -> str:
    """Fetch ``url`` and return the decoded text body.

    Thin wrapper around :func:`fetch_response` for callers that only need
    the body; raises :class:`FetchError` with full diagnostics on failure.
    """
    return fetch_response(
        url,
        timeout=timeout,
        total_timeout=total_timeout,
        throttle=throttle,
        opener=opener,
        headers=headers,
    ).text
