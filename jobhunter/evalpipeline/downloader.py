"""HTTP downloading for the stage-2 evaluation pipeline (Phase 1).

Fetching with retries/backoff, per-domain throttling, response decoding and
error classification, the optional headless-browser fallback for
JS-rendered pages, and the concurrent download-phase orchestration
(``phase_download``).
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
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from typing import Any, Callable

from .browser import BROWSER_RENDER_ENABLED, render_with_headless_browser
from .extractor import (
    MIN_DESCRIPTION_CHARS,
    ExtractionError,
    _looks_like_page_chrome,
    extract_description,
)
from .utils import USER_AGENT, job_key, now_iso, sha256_text, write_json_atomic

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

ERROR_KIND_DESCRIPTIONS = {
    "invalid_url": "URL is not http(s)",
    "http_401": "authentication required (permanent; not bypassed)",
    "http_403": "access forbidden / bot-blocked (permanent; not bypassed)",
    "http_404": "job page no longer exists (permanent)",
    "http_410": "job page permanently removed (permanent)",
    "http_429": "rate limited (temporary; will retry later)",
    "http_5xx": "server error (temporary; will retry later)",
    "timeout": "request timed out (temporary; will retry later)",
    "network": "network/connection error (temporary; will retry later)",
    "non_html": "response is not an HTML page",
    "empty_html": "server returned an empty page",
    "cookie_wall": "page shows only cookie/consent content",
    "javascript_required": "page content is rendered by JavaScript",
    "missing_description": "page loaded but no job description found",
    "too_short": "extracted description below minimum length",
    "unknown": "unclassified failure",
}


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


def download_url(url: str, timeout: int = DOWNLOAD_CONNECT_TIMEOUT,
                 opener: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Fetch a URL with retries and backoff. Returns a result dict; never raises
    for HTTP/network failures (they are reported in the dict).

    Retry policy:
    - Temporary failures (429, 5xx, timeouts, connection errors) are retried
      up to MAX_RETRIES times with exponential backoff + jitter; an explicit
      Retry-After header on 429/5xx responses is honored (capped).
    - Permanent failures (401/403/404/410 and other 4xx) are never retried
      and never circumvented.
    """
    result: dict[str, Any] = {
        "final_url": None,
        "http_status": None,
        "content_type": None,
        "html": None,
        "error": None,
        "error_kind": None,
        "retries": 0,
        "retry_after_seconds": None,
    }
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        result["error"] = f"invalid URL: {url!r}"
        result["error_kind"] = "invalid_url"
        return result

    opener = opener or urllib.request.urlopen
    deadline = time.monotonic() + DOWNLOAD_TOTAL_TIMEOUT
    last_exc: Exception | None = None
    for attempt in range(MAX_RETRIES + 1):
        req = urllib.request.Request(url, headers=dict(REQUEST_HEADERS))
        try:
            # Per-read timeout shrinks as the overall budget runs down.
            remaining = deadline - time.monotonic()
            read_timeout = max(1.0, min(float(timeout), remaining))
            with opener(req, timeout=read_timeout) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                body = resp.read()
                content_type = ""
                retry_after = None
                headers = getattr(resp, "headers", None)
                if headers is not None:
                    content_type = headers.get("Content-Type", "") or ""
                    retry_after = _parse_retry_after(headers.get("Retry-After"))
                final_url = resp.geturl() if hasattr(resp, "geturl") else url
            result["http_status"] = status
            result["content_type"] = content_type
            result["final_url"] = final_url
            status = int(status) if status else 200
            if status >= 400:
                kind = _classify_http_status(status)
                result["error_kind"] = kind
                result["error"] = f"HTTP {status}"
                result["retry_after_seconds"] = retry_after
                if kind in ("http_429", "http_5xx") and attempt < MAX_RETRIES:
                    wait = _backoff_delay(attempt, retry_after)
                    result["retries"] += 1
                    time.sleep(wait)
                    continue
                # Permanent client error (or retries exhausted): report, do not
                # retry, do not circumvent.
                return result
            result["html"] = decode_response_body(body, content_type)
            result["error"] = None
            result["error_kind"] = None
            return result
        except urllib.error.HTTPError as exc:
            result["http_status"] = exc.code
            result["final_url"] = url
            headers = exc.headers
            retry_after = _parse_retry_after(
                headers.get("Retry-After") if headers else None)
            result["retry_after_seconds"] = retry_after
            kind = _classify_http_status(exc.code)
            result["error_kind"] = kind
            result["error"] = f"HTTP {exc.code}"
            if kind in ("http_429", "http_5xx") and attempt < MAX_RETRIES:
                result["retries"] += 1
                time.sleep(_backoff_delay(attempt, retry_after))
                continue
            return result
        except (TimeoutError, socket.timeout) as exc:
            last_exc = exc
            result["error_kind"] = "timeout"
            result["error"] = f"timeout: {exc}"
        except (urllib.error.URLError, OSError, ValueError, HTTPException) as exc:
            last_exc = exc
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (TimeoutError, socket.timeout)):
                result["error_kind"] = "timeout"
                result["error"] = f"timeout: {reason}"
            else:
                result["error_kind"] = "network"
                result["error"] = f"{type(exc).__name__}: {reason}"

        if attempt < MAX_RETRIES and time.monotonic() < deadline:
            result["retries"] += 1
            time.sleep(_backoff_delay(attempt, None))

    if result["error_kind"] in (None, "timeout", "network"):
        detail = f"{type(last_exc).__name__}: {last_exc}" if last_exc else \
            "request failed"
        if result["error_kind"] == "timeout":
            result["error"] = f"timeout after {MAX_RETRIES + 1} attempts"
        else:
            result["error"] = detail
        result.setdefault("error_kind", "network")
    return result


def _backoff_delay(attempt: int, retry_after: float | None) -> float:
    """Exponential backoff with jitter; an explicit Retry-After wins."""
    if retry_after is not None:
        return retry_after
    delay = RETRY_BACKOFF_BASE * (2 ** attempt)
    delay = min(delay, RETRY_BACKOFF_CAP)
    return delay + random.uniform(0, min(1.0, delay / 2))


def download_job(job: dict[str, Any], throttle: DomainThrottle,
                 opener: Callable[..., Any] | None = None,
                 allow_browser_fallback: bool = True) -> dict[str, Any]:
    """Download and extract the description for one job. Returns a record that
    preserves the full original job metadata. Never raises.

    The record carries diagnostics for every failure mode: `error_kind`
    (see ERROR_KIND_DESCRIPTIONS), `http_status`, `retries` and
    `download_error`."""
    record: dict[str, Any] = dict(job)
    record["download_status"] = "failed"
    record["http_status"] = None
    record["extraction_method"] = None
    record["download_error"] = None
    record["error_kind"] = None
    record["retries"] = 0
    record["downloaded_at"] = None
    record["content_hash"] = None

    url = str(job.get("url") or "").strip()
    if not url:
        record["download_error"] = "no URL in job record"
        record["error_kind"] = "invalid_url"
        return record

    domain = urllib.parse.urlparse(url).netloc.lower()
    throttle.acquire(domain)
    try:
        fetched = download_url(url, opener=opener)
    finally:
        throttle.release(domain)

    record["http_status"] = fetched["http_status"]
    record["final_url"] = fetched["final_url"] or url
    record["retries"] = fetched.get("retries", 0)
    record["error_kind"] = fetched.get("error_kind") or "unknown"
    if fetched["error"]:
        record["download_error"] = fetched["error"]
        return record

    content_type = fetched["content_type"] or ""
    html_text = fetched["html"] or ""
    if "html" not in content_type.lower() and "xml" not in content_type.lower() \
            and not html_text.lstrip().startswith("<"):
        record["error_kind"] = "non_html"
        record["download_error"] = \
            f"non-HTML response (Content-Type: {content_type or 'unknown'})"
        return record

    try:
        text, method = extract_description(html_text)
    except ExtractionError as exc:
        kind = getattr(exc, "kind", "missing_description")
        record["error_kind"] = kind
        # Last resort for client-rendered pages: an already-installed
        # headless browser (no new dependency). Never used to bypass access
        # restrictions; only to render pages whose content is JS-generated.
        if allow_browser_fallback and kind == "javascript_required" \
                and BROWSER_RENDER_ENABLED:
            rendered = render_with_headless_browser(url)
            if rendered:
                try:
                    text, method = extract_description(rendered)
                    if (
                        len(text.strip()) >= MIN_DESCRIPTION_CHARS
                        and not _looks_like_page_chrome(text)
                    ):
                        record["description_text"] = text
                        record["extraction_method"] = method
                        record["rendered_with"] = "headless-browser"
                        record["download_status"] = "success"
                        record["content_hash"] = sha256_text(text)
                        record["downloaded_at"] = now_iso()
                        record["error_kind"] = None
                        record["download_error"] = None
                        return record
                except ExtractionError:
                    pass  # fall through: report the original plain-fetch failure
        record["download_error"] = f"extraction failed: {exc}"
        return record

    if len(text.strip()) < MIN_DESCRIPTION_CHARS:
        record["error_kind"] = "too_short"
        record["download_error"] = (
            f"description too short or navigation-only ({len(text.strip())} chars)"
        )
        return record

    record["description_text"] = text
    record["extraction_method"] = method
    record["download_status"] = "success"
    record["content_hash"] = sha256_text(text)
    record["downloaded_at"] = now_iso()
    record["error_kind"] = None
    record["download_error"] = None
    return record


def phase_download(jobs: list[dict[str, Any]], workers: int, refresh: bool,
                   existing_descriptions: dict[str, dict[str, Any]],
                   output_path: Path, report_path: Path,
                   opener: Callable[..., Any] | None = None,
                   progress: Callable[[str], None] | None = None) -> dict[str, dict[str, Any]]:
    """Run the concurrent download phase. Returns {job_key: record}."""
    emit = progress or (lambda msg: print(msg, flush=True))
    emit("PHASE 1: DOWNLOADING DESCRIPTIONS")
    emit(f"Jobs: {len(jobs)} | workers: {workers} | refresh: {refresh}")
    emit("")

    results: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
    report_entries: list[dict[str, Any]] = []
    lock = threading.Lock()
    counter = {"done": 0}
    throttle = DomainThrottle()

    def label(job: dict[str, Any]) -> str:
        title = str(job.get("title") or "")[:40]
        return title or str(job.get("url") or job.get("source_id") or "?")

    def worker(job: dict[str, Any]) -> dict[str, Any]:
        key = job_key(job)
        with lock:
            counter["done"] += 1
            n = counter["done"]

        # Cache reuse: same URL and unchanged content -> skip the download.
        cached = existing_descriptions.get(key)
        url = str(job.get("url") or "").strip()
        if (
            not refresh
            and cached
            and cached.get("download_status") == "success"
            and str(cached.get("url", "")).strip().rstrip("/") == url.rstrip("/")
        ):
            record = dict(job)
            for field in ("final_url", "http_status", "extraction_method",
                          "downloaded_at", "content_hash", "description_text"):
                if field in cached:
                    record[field] = cached[field]
            record["download_status"] = "cached"
            record["cache_hit"] = True
            return record

        # Permanent-failure caching: 401/403/404/410 and other non-self-
        # healing failures recorded on a previous run are NOT re-downloaded
        # (they will not fix themselves, and re-fetching wastes bandwidth and
        # hammers the site). Temporary failures (429/5xx/timeouts/network)
        # are retried on every run. --refresh overrides everything.
        if (
            not refresh
            and cached
            and cached.get("download_status") == "failed"
            and cached.get("error_kind") in PERMANENT_FAILURE_KINDS
            and str(cached.get("url", "")).strip().rstrip("/") == url.rstrip("/")
        ):
            record = dict(job)
            for field in ("final_url", "http_status", "error_kind",
                          "download_error", "downloaded_at"):
                if field in cached:
                    record[field] = cached[field]
            record["download_status"] = "failed"
            record["cache_hit"] = True
            record["note"] = (
                "permanent failure from a previous run; not re-downloaded "
                "(use --refresh to retry)"
            )
            emit(f"[{n}/{len(jobs)}] Skipping {label(job)} "
                 f"({record.get('error_kind')}: permanent failure)")
            return record

        emit(f"[{n}/{len(jobs)}] Downloading {label(job)}")
        record = download_job(job, throttle, opener=opener)
        record["cache_hit"] = False
        record["failed_at"] = (
            now_iso() if record.get("download_status") == "failed" else None
        )
        return record

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(worker, job) for job in jobs]
        for fut in as_completed(futures):
            record = fut.result()
            results[job_key(record)] = record

    # Merge with previous cache entries:
    # - a failed re-download never overwrites a good cached description
    # - permanent failures from previous runs are carried forward so later
    #   runs skip them without re-fetching
    merged: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
    for job in jobs:
        key = job_key(job)
        new = results.get(key)
        old = existing_descriptions.get(key)
        if new and new.get("download_status") in ("success", "cached"):
            merged[key] = new
        elif old and old.get("download_status") == "success":
            # Fresh attempt failed; keep the old successful description.
            old = dict(old)
            old["download_status"] = "cached"
            old["cache_hit"] = True
            old["note"] = "re-download failed; kept previous successful description"
            merged[key] = old
        elif new and new.get("download_status") == "failed":
            if (
                not refresh
                and old
                and old.get("download_status") == "failed"
                and old.get("error_kind") in PERMANENT_FAILURE_KINDS
            ):
                # Permanent failure known from before: keep the original
                # diagnosis instead of overwriting it with a fresh attempt.
                old = dict(old)
                old["cache_hit"] = True
                old.setdefault(
                    "note",
                    "permanent failure from a previous run; not re-downloaded "
                    "(use --refresh to retry)",
                )
                merged[key] = old
            else:
                merged[key] = new
        elif new:
            merged[key] = new
        elif old:
            merged[key] = old

    # Download report (one entry per job in shortlist order).
    success = failed = cached = 0
    for job in jobs:
        key = job_key(job)
        rec = merged.get(key, {})
        status = rec.get("download_status", "failed")
        if status == "success":
            success += 1
        elif status == "cached":
            cached += 1
        else:
            failed += 1
        report_entries.append({
            "source_id": job.get("source_id"),
            "title": job.get("title"),
            "company": job.get("company"),
            "url": job.get("url"),
            "download_status": status,
            "http_status": rec.get("http_status"),
            "final_url": rec.get("final_url"),
            "extraction_method": rec.get("extraction_method"),
            "content_hash": rec.get("content_hash"),
            "downloaded_at": rec.get("downloaded_at"),
            "error": rec.get("download_error"),
            "error_kind": rec.get("error_kind"),
            "retries": rec.get("retries", 0),
            "cache_hit": rec.get("cache_hit", False),
            "note": rec.get("note"),
        })

    # Failure-type breakdown for diagnostics.
    failures_by_kind: dict[str, int] = {}
    for rec in merged.values():
        if rec.get("download_status") == "failed":
            kind = rec.get("error_kind") or "unknown"
            failures_by_kind[kind] = failures_by_kind.get(kind, 0) + 1

    descriptions_payload = {
        "generated_at": now_iso(),
        "count": len(merged),
        "descriptions": list(merged.values()),
    }
    write_json_atomic(output_path, descriptions_payload)

    report_payload = {
        "generated_at": now_iso(),
        "count": len(report_entries),
        "success": success,
        "cached": cached,
        "failed": failed,
        "failures_by_kind": failures_by_kind,
        "jobs": report_entries,
    }
    write_json_atomic(report_path, report_payload)

    emit(f"\n[{len(jobs)}/{len(jobs)}] Download complete")
    emit(f"\nSuccessful: {success}")
    emit(f"Cached (reused): {cached}")
    emit(f"Failed: {failed}")
    for kind, count in sorted(failures_by_kind.items(),
                              key=lambda kv: -kv[1]):
        detail = ERROR_KIND_DESCRIPTIONS.get(kind, kind)
        emit(f"  - {kind}: {count} ({detail})")
    return merged
