"""HTTP downloading for the stage-2 evaluation pipeline (Phase 1).

Adapts the shared fetch primitive (:mod:`jobhunter.common.http`) to the
pipeline's record/report schemas: ``download_url()`` returns a result dict
and never raises, ``download_job()`` adds extraction + optional
headless-browser fallback, and ``phase_download()`` orchestrates the
concurrent download phase with caching.
"""
from __future__ import annotations

import threading
import urllib.parse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from jobhunter.common.http import (
    DOWNLOAD_CONNECT_TIMEOUT,
    DOWNLOAD_TOTAL_TIMEOUT,
    MAX_RETRIES,
    PERMANENT_FAILURE_KINDS,
    DomainThrottle,
    FetchError,
    fetch_response,
)
from jobhunter.common.jobs import job_key
from jobhunter.common.json_io import now_iso, sha256_text, write_json

from .browser import BROWSER_RENDER_ENABLED, render_with_headless_browser
from .completeness import extraction_suspicion
from .extractor import (
    MIN_DESCRIPTION_CHARS,
    ExtractionError,
    _looks_like_page_chrome,
    extract_description,
)
from .recovery import recover_description
from .source_providers import get_description_from_source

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
    "embed_shell_unrecovered": (
        "page appears to be an ATS embed shell; description could not be "
        "recovered (manual review recommended)"
    ),
    "source_api_http_error": (
        "source API request failed (temporary; retried on later runs)"
    ),
    "source_api_missing_offer": (
        "source API reports the offer as missing or closed (temporary)"
    ),
    "source_api_extract_failed": (
        "source API response contained no usable description (temporary)"
    ),
    "unknown": "unclassified failure",
}

# Bumped when download/extraction behavior changes so stale cached records
# (from older versions) are re-downloaded.
# v3: source providers (jobgether MCP getJob) added; the permanent
# http_403 cache entries recorded before the provider existed are stale.
DOWNLOAD_CACHE_VERSION = 3


def _cache_version_ok(rec: dict[str, Any]) -> bool:
    """Cache entries from older downloader versions are not trusted (their
    extraction may predate the embed-shell guard)."""
    return rec.get("download_cache_version") == DOWNLOAD_CACHE_VERSION


def _legacy_error_message(exc: FetchError) -> str:
    """Render a FetchError as the short, stable ``error`` string of the
    download record/report schema ("HTTP 429", "invalid URL: 'x'",
    "timeout after N attempts"). Keeps the record schema unchanged from
    before the fetch core moved to jobhunter.common.http."""
    kind = exc.kind
    if kind == "invalid_url":
        return f"invalid URL: {exc.url!r}"
    if exc.http_status is not None:
        return f"HTTP {exc.http_status}"
    if kind == "timeout":
        return f"timeout after {exc.retries + 1} attempts"
    if kind == "network":
        detail = str(exc)
        # Strip the common "Cause: <detail> for <url> after N attempt(s)"
        # wrapper down to "Cause: <detail>", as the legacy record had.
        marker = f" for {exc.url} after "
        if marker in detail:
            detail = detail.split(marker, 1)[0]
        return detail
    return str(exc)


def download_url(url: str, timeout: int = DOWNLOAD_CONNECT_TIMEOUT,
                 opener: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Fetch a URL with retries and backoff. Returns a result dict; never
    raises for HTTP/network failures (they are reported in the dict).
    Retries temporary failures (429/5xx/timeouts/network) with backoff +
    jitter; permanent failures (401/403/404/410) are never retried.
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
    try:
        fetched = fetch_response(
            url,
            timeout=timeout,
            total_timeout=DOWNLOAD_TOTAL_TIMEOUT,
            opener=opener,
        )
    except FetchError as exc:
        result["http_status"] = exc.http_status
        result["final_url"] = exc.final_url
        result["retries"] = exc.retries
        result["retry_after_seconds"] = exc.retry_after
        result["error_kind"] = exc.kind
        result["error"] = _legacy_error_message(exc)
        return result

    result["http_status"] = fetched.status
    result["content_type"] = fetched.content_type
    result["final_url"] = fetched.final_url
    result["html"] = fetched.text
    result["retries"] = fetched.retries
    return result


def download_job(job: dict[str, Any], throttle: DomainThrottle,
                 opener: Callable[..., Any] | None = None,
                 allow_browser_fallback: bool = True) -> dict[str, Any]:
    """Download and extract the description for one job. Returns a record
    preserving the full original job metadata. Never raises; the record
    carries diagnostics for every failure mode (error_kind, http_status,
    retries, download_error).
    """
    record: dict[str, Any] = dict(job)
    record["download_status"] = "failed"
    record["download_cache_version"] = DOWNLOAD_CACHE_VERSION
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
        # Last resort for JS-rendered pages: an already-installed headless
        # browser. Never used to bypass access restrictions.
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

    # Completeness guard: shell pages (ATS embeds rendering client-side) can
    # yield short "successful" extractions. When suspicious, try to recover
    # the real description from referenced ATS embed URLs.
    suspicious, reasons = extraction_suspicion(html_text, text, method)
    if suspicious:
        record["extraction_suspicious"] = True
        record["extraction_suspicion_reasons"] = reasons
        recovered = _attempt_recovery(
            html_text, url, throttle, opener, allow_browser_fallback
        )
        if recovered:
            rec_text, rec_method = recovered
            record["description_text"] = rec_text
            record["extraction_method"] = rec_method
            record["content_hash"] = sha256_text(rec_text)
            record["recovered_with"] = "ats-embed"
            record["extraction_suspicion_reasons"] = reasons + ["recovered"]
        else:
            # Recovery failed: route to review instead of letting the AI
            # evaluate a shell extraction.
            record["download_status"] = "failed"
            record["error_kind"] = "embed_shell_unrecovered"
            record["download_error"] = (
                "extraction looks like page shell "
                f"({', '.join(reasons)}); ATS embed recovery found no "
                "description"
            )
            record["description_text"] = None
            record["content_hash"] = None
    else:
        record.pop("extraction_suspicious", None)
        record.pop("extraction_suspicion_reasons", None)
    return record


def _attempt_recovery(html_text: str, url: str, throttle: DomainThrottle,
                      opener: Callable[..., Any] | None,
                      allow_browser_fallback: bool
                      ) -> tuple[str, str] | None:
    """Generic ATS-embed recovery; returns (text, method) or None.

    Fetches only public content referenced by the page, through the shared
    fetch primitive with the caller's throttle and opener. The headless
    browser is only a last resort, never to bypass access restrictions.
    """

    def fetch(candidate: str) -> str | None:
        try:
            cand_throttle_domain = urllib.parse.urlparse(candidate).netloc.lower()
            throttle.acquire(cand_throttle_domain)
            try:
                fetched = fetch_response(candidate, opener=opener)
            finally:
                throttle.release(cand_throttle_domain)
        except FetchError:
            return None
        return fetched.text

    try:
        result = recover_description(html_text, url, fetch, extract_description)
    except Exception:
        result = None
    if result:
        return result
    if allow_browser_fallback and BROWSER_RENDER_ENABLED:
        rendered = render_with_headless_browser(url)
        if rendered:
            try:
                text, method = extract_description(rendered)
                suspicious, _ = extraction_suspicion(rendered, text, method)
                if text.strip() and not suspicious \
                        and not _looks_like_page_chrome(text):
                    return text, method
            except ExtractionError:
                pass
    return None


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

        # Cache reuse: same URL, unchanged content, current downloader
        # version -> skip the download.
        cached = existing_descriptions.get(key)
        url = str(job.get("url") or "").strip()
        if (
            not refresh
            and cached
            and cached.get("download_status") == "success"
            and _cache_version_ok(cached)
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

        # Source provider (e.g. jobgether's official MCP API): sources whose
        # HTML pages sit behind a bot wall are served from their sanctioned
        # public agent API instead. Successes are cached like any other
        # description; provider failures fall through to the HTML path.
        outcome = get_description_from_source(job, throttle, opener=opener)
        if outcome is not None and outcome.success:
            record = dict(job)
            record["description_text"] = outcome.text
            record["extraction_method"] = outcome.method
            record["download_status"] = "success"
            record["download_cache_version"] = DOWNLOAD_CACHE_VERSION
            record["content_hash"] = sha256_text(outcome.text or "")
            record["downloaded_at"] = now_iso()
            record["http_status"] = None
            record["final_url"] = url or None
            record["error_kind"] = None
            record["download_error"] = None
            record["cache_hit"] = False
            record.update(outcome.details)
            record["failed_at"] = None
            emit(f"[{n}/{len(jobs)}] Fetched {label(job)} "
                 f"via source API ({outcome.method})")
            return record

        # Permanent-failure caching: 401/403/404/410 from a previous run are
        # NOT re-downloaded (they will not fix themselves). Temporary
        # failures (429/5xx/timeouts/network) are retried every run.
        # --refresh overrides everything.
        if (
            not refresh
            and cached
            and cached.get("download_status") == "failed"
            and cached.get("error_kind") in PERMANENT_FAILURE_KINDS
            and _cache_version_ok(cached)
            and str(cached.get("url", "")).strip().rstrip("/") == url.rstrip("/")
        ):
            record = dict(job)
            record["download_cache_version"] = DOWNLOAD_CACHE_VERSION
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

    # Merge with previous cache entries: a failed re-download never
    # overwrites a good cached description; permanent failures from
    # previous runs are carried forward.
    merged: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
    for job in jobs:
        key = job_key(job)
        new = results.get(key)
        old = existing_descriptions.get(key)
        if new and new.get("download_status") in ("success", "cached"):
            merged[key] = new
        elif old and old.get("download_status") == "success" \
                and _cache_version_ok(old):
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
                and _cache_version_ok(old)
            ):
                # Permanent failure known from before: keep the original
                # diagnosis.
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
        elif old and _cache_version_ok(old):
            merged[key] = old

    # Download report (one entry per job in input order).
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
    write_json(output_path, descriptions_payload)

    report_payload = {
        "generated_at": now_iso(),
        "count": len(report_entries),
        "success": success,
        "cached": cached,
        "failed": failed,
        "failures_by_kind": failures_by_kind,
        "jobs": report_entries,
    }
    write_json(report_path, report_payload)

    emit(f"\n[{len(jobs)}/{len(jobs)}] Download complete")
    emit(f"\nSuccessful: {success}")
    emit(f"Cached (reused): {cached}")
    emit(f"Failed: {failed}")
    for kind, count in sorted(failures_by_kind.items(),
                              key=lambda kv: -kv[1]):
        detail = ERROR_KIND_DESCRIPTIONS.get(kind, kind)
        emit(f"  - {kind}: {count} ({detail})")
    return merged
