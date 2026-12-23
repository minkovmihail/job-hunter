#!/usr/bin/env python3
"""
jobgether.com collector: fetch, normalize, filter, store, and export.

Implements the collector module contract used by scripts/update_jobs.py:

- NAME: str, the collector name (matches this folder's name)
- run() -> int: entry point returning an exit code (0 = success)

Site-specific behavior (verified against the live API; see fetcher.py and
parser.py docstrings):

- The HTML search page is behind a Cloudflare challenge (HTTP 403 for
  direct fetches), so this collector uses the site's official public
  JSON API (https://jobgether.com/astroapi/ai/jobs.json,
  robots.txt-allowed, documented at /developers). It returns a compact
  offer schema with the exact postedAt timestamp — no detail pages are
  fetched (offer pages are Cloudflare-protected anyway).
- One API request per configured include_keyword (OR logic across
  keywords), unioned by offer id; sort=date (newest-first), 25 offers
  per page, pages 1-10 (server-enforced), so at most 250 offers per
  keyword. The API has no total counter: hasMore/empty pages end the
  crawl.
- When posted_within_days is configured within the API's supported 1-90
  day range, the crawl sends it as the server-side postedWithin filter
  (user decision); otherwise the crawl stops at the first offer older
  than the window on pages 2+.
- includeHybrid / remoteType=hybrid consistently return HTTP 504 (server
  timeout), so the API default (Full Remote only) is used (user decision).
- Every job is Full Remote: location is always "Remote" (user decision)
  and the offer's geographic string is preserved under location_geo /
  raw. Regions are derived from the location's first geo token (continent):
  "Europe, ..." → ["Europe"], "Anywhere, ..." → ["Worldwide"].
- The API's keyword search matches title, company, and job functions
  (role tags), so skills feed the deterministic include-keyword gate
  (keyword_matches) like the other skills-aware collectors.

Pipeline steps (A–H), mirroring the jsgurujobs/devbg collectors:
- A. Fetch API pages per keyword + normalize + raw snapshot
- C. Apply keyword matching
- E. Apply deterministic filters
- F. Deduplicate and update SQLite storage
- G. Export JSON outputs atomically
- H. Print run summary

Writes are atomic (temp file → rename); previous outputs are preserved on
failure. Exit codes: 0 = success, 1 = pipeline error, 130 = interrupted.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from typing import Any

from jobhunter.common.http import DomainThrottle, FetchError, fetch_text
from jobhunter.common.json_io import write_json
from jobhunter.common.pipeline import (
    apply_filters,
    export_jobs,
    load_config,
    print_step,
    print_summary,
    run_collector,
)
from jobhunter.common.storage import ingest, parse_posted
from jobhunter.root import require_root

# Sibling modules, imported relatively so they can never shadow global names.
from .fetcher import (
    MAX_PAGES,
    MAX_POSTED_WITHIN,
    MIN_POSTED_WITHIN,
    build_search_url,
    parse_page,
)
from .parser import parse_offer
from .filters import (
    evaluate_jobgether,
    keyword_matches,
)

NAME = "jobgether"

# Politeness: keep consecutive requests to the site >= 1s apart.
THROTTLE = DomainThrottle(min_interval=1.0)

# Location/region mapping is a user decision (see the module docstring):
# every offer is Full Remote → location "Remote"; regions come from the
# offer's first geo token (continent), with "Anywhere" = Worldwide.
REMOTE_LOCATION = "Remote"


def _normalize_job(parsed: dict[str, Any]) -> dict[str, Any]:
    """Convert a parsed API offer into the shared job schema.

    Field names match the remotejobdaily normalized schema (source,
    source_id, title, company, url, location, category, regions,
    posted_at, salary_text, salary_value, seniority, contract, ...) so the
    shared pipeline.evaluate()/ingest() work unchanged. Extra
    jobgether-specific fields (location_geo, work_format, skills, raw)
    are kept for downstream consumers.
    """
    return {
        "source": NAME,
        "source_id": parsed.get("source_id"),
        "title": parsed.get("title", ""),
        "company": parsed.get("company", ""),
        "url": parsed.get("url", ""),
        "location": REMOTE_LOCATION,  # every offer is Full Remote (user decision)
        "location_geo": parsed.get("location_geo", ""),
        "category": None,
        "regions": parsed.get("regions", []),
        "posted_at": parsed.get("posted_at"),
        "salary_text": parsed.get("salary_text", ""),
        "salary_value": None,  # API exposes no numeric salary (conservative)
        "seniority": parsed.get("seniority"),
        "contract": parsed.get("contract"),
        "work_format": parsed.get("work_format"),
        "skills": parsed.get("skills", []),
        "description": None,  # API exposes no description (stage 2 downloads it)
        "raw": parsed.get("raw", {}),
    }


def run() -> int:
    """Collector entry point required by the collector contract."""
    return run_collector(run_pipeline)


def run_pipeline(now: datetime | None = None) -> int:
    """Execute all pipeline steps in order.

    ``now`` overrides the current UTC time used for posting-age decisions
    (stale-offer crawl stops, filter evaluation); it defaults to
    ``datetime.now(timezone.utc)`` and exists so tests can evaluate the
    pipeline against a fixed clock.
    """
    print("\n" + "=" * 70)
    print("JOB HUNTER — JOBGETHER UPDATE PIPELINE")
    print("=" * 70)

    root = require_root()

    config, include_keywords = load_config(root)
    if config is None:
        return 1

    # Paths
    raw_dir = root / "data" / "raw" / "jobgether"
    processed_dir = root / "data" / "processed"
    db_path = root / "data" / "jobs.sqlite3"

    # Output files
    latest_snapshot_json = raw_dir / "latest.json"
    all_jobs_path = processed_dir / "all_jobs.json"
    keyword_matches_path = processed_dir / "keyword_matches.json"
    shortlist_path = processed_dir / "shortlist.json"
    rejected_path = processed_dir / "rejected_jobs.json"

    now = now or datetime.now(timezone.utc)
    now_iso = now.isoformat()

    # -------------------------------------------------------------------------
    # STEP A: Fetch API listings (one search request per keyword, OR logic)
    # -------------------------------------------------------------------------
    print_step("A", "Fetching jobgether API listings...")

    jobs_by_id: dict[str, dict[str, Any]] = {}
    keyword_match_ids: set[str] = set()
    any_fetch_failed = False

    keywords = include_keywords or [""]
    for keyword in keywords:
        label = keyword or "(all jobs)"
        try:
            offers = _crawl_keyword(keyword, now, config)
        except FetchError as exc:
            # Every retry failed for this keyword: report and continue with
            # the other keywords (the run still produces useful output).
            any_fetch_failed = True
            print_step("A", f"✗ Failed to fetch listings for '{label}': {exc}", file=sys.stderr)
            continue

        found = 0
        for offer in offers:
            job_id = str(offer.get("source_id") or "")
            if not job_id:
                continue
            keyword_match_ids.add(job_id)
            if job_id not in jobs_by_id:
                jobs_by_id[job_id] = _normalize_job(offer)
                found += 1
        print_step("A", f"✓ keyword '{label}': {len(offers)} offer(s), {found} new")

    if not jobs_by_id:
        print_step("A", "✗ No jobs collected", file=sys.stderr)
        if any_fetch_failed:
            print("\nAll listing fetches failed; preserving previous outputs.", file=sys.stderr)
            return 1
        print("WARNING: No jobs found for configured keywords.", file=sys.stderr)
        return 1

    normalized_jobs = list(jobs_by_id.values())
    # Newest first by posted date when known (missing dates sort last).
    normalized_jobs.sort(key=lambda j: (j.get("posted_at") or "", str(j.get("source_id") or "")))

    # Save JSON snapshot atomically.
    raw_dir.mkdir(parents=True, exist_ok=True)
    snapshot_payload = {
        "source": NAME,
        "generated_at": now_iso,
        "keywords": include_keywords,
        "count": len(normalized_jobs),
        "jobs": normalized_jobs,
    }
    write_json(latest_snapshot_json, snapshot_payload)
    print_step(
        "A",
        f"✓ Collected {len(normalized_jobs)} unique job(s) from {len(keywords)} search(es)",
    )

    # -------------------------------------------------------------------------
    # STEP C: Apply keyword matching
    # -------------------------------------------------------------------------
    print_step("C", "Applying keyword matching...")

    if include_keywords:
        keyword_match_jobs = [
            job for job in normalized_jobs
            if str(job.get("source_id")) in keyword_match_ids
            or keyword_matches(job, include_keywords)
        ]
        print_step("C", f"✓ {len(keyword_match_jobs)} jobs match configured keywords")
    else:
        print_step("C", "No include keywords configured; all jobs treated as keyword matches")
        keyword_match_jobs = normalized_jobs

    # -------------------------------------------------------------------------
    # STEP E: Apply deterministic filters
    # -------------------------------------------------------------------------
    print_step("E", "Applying deterministic filters...")

    passed_jobs, rejected_jobs, rejection_reasons = apply_filters(
        normalized_jobs,
        lambda job: evaluate_jobgether(job, config, now),
    )

    print_step("E", f"✓ {len(passed_jobs)} jobs passed all filters")
    print_step("E", f"✓ {len(rejected_jobs)} jobs rejected")

    # -------------------------------------------------------------------------
    # STEP F: Deduplicate and update storage
    # -------------------------------------------------------------------------
    print_step("F", "Deduplicating and updating SQLite database...")

    stats = ingest(normalized_jobs, config, db_path, now)

    print_step("F", f"✓ Inserted {stats['inserted']} new jobs, updated {stats['updated']} existing jobs")

    # -------------------------------------------------------------------------
    # STEP G: Export JSON files
    # -------------------------------------------------------------------------
    print_step("G", "Exporting JSON files...")

    try:
        processed_dir.mkdir(parents=True, exist_ok=True)
        export_jobs(root, NAME, now_iso, [
            (all_jobs_path, normalized_jobs, None),
            (keyword_matches_path, keyword_match_jobs, {"keywords": include_keywords}),
            (shortlist_path, passed_jobs, None),
            (rejected_path, rejected_jobs, None),
        ])
    except Exception as exc:
        print_step("G", f"✗ Export failed: {exc}", file=sys.stderr)
        return 1

    # -------------------------------------------------------------------------
    # STEP H: Print summary
    # -------------------------------------------------------------------------
    print_summary(
        root,
        source_label="jobgether.com",
        collected_label="Jobs collected",
        collected=len(normalized_jobs),
        stats=stats,
        include_keywords=include_keywords,
        keyword_matches=len(keyword_match_jobs),
        passed_jobs=passed_jobs,
        rejected_jobs=rejected_jobs,
        rejection_reasons=rejection_reasons,
        export_paths=[
            latest_snapshot_json, all_jobs_path, keyword_matches_path,
            shortlist_path, rejected_path,
        ],
    )

    return 0


def _posted_within_days(config: dict[str, Any]) -> int | None:
    """posted_within_days as an API-compatible int (1-90), else None.

    The server-side ``postedWithin`` filter is only used when the
    configured window is within the API's supported range (user decision);
    otherwise the crawl falls back to the stale-offer stop on pages 2+.
    Non-numeric / out-of-range values (0, 91+) return None.
    """
    days = config.get("posted_within_days")
    if days is None:
        return None
    try:
        value = int(days)
    except (TypeError, ValueError):
        return None
    if MIN_POSTED_WITHIN <= value <= MAX_POSTED_WITHIN:
        return value
    return None


def _crawl_keyword(keyword: str, now: datetime, config: dict[str, Any]) -> list[dict[str, Any]]:
    """Fetch API pages for one keyword; return parsed offers.

    Site-specific pagination logic:

    - ``sort=date`` returns offers newest-first, so when posted_within_days
      is configured within the API's 1-90 range the crawl sends it as the
      server-side ``postedWithin`` filter and the first stale offer ends
      the crawl (pages 2+ only — page 1 is read in full, matching the
      other collectors' premium-card caveat).
    - Without a supported window, the crawl still stops at the first
      stale offer on pages 2+ (the deterministic evaluate() pass rejects
      stale jobs; this only saves request volume).
    - The API has no total counter: ``hasMore`` False or an empty page
      ends the crawl; MAX_PAGES is a malformed-response guard.

    Raises FetchError only when the *first* page fails after retries;
    later-page failures are logged and end the crawl gracefully.
    """
    window = _posted_within_days(config)
    url = build_search_url(keyword, page=1, posted_within_days=window)
    text = fetch_text(url, throttle=THROTTLE)  # raises FetchError after retries

    offers: list[dict[str, Any]] = []
    page = 1
    while True:
        try:
            parsed_page = parse_page(text)
        except ValueError as exc:
            print(
                f"WARNING: could not parse jobgether API page {page} of "
                f"'{keyword or '(all)'}': {exc}; ending crawl",
                file=sys.stderr,
                flush=True,
            )
            break
        page_offers = parsed_page["jobs"]
        has_more = parsed_page["has_more"]

        if not page_offers:
            break  # empty page: no more offers

        for offer in page_offers:
            job = parse_offer(offer)
            if job is None:
                continue  # malformed offer: skipped with a warning, never fatal
            offers.append(job)

        # Pages 2+ are strictly newest-first, so only they may stop at a
        # stale offer (page 1 may carry pinned offers).
        if page >= 2 and _page_has_stale(page_offers, now, config):
            break

        if not has_more:
            break  # last page per the API's pagination flag

        if page >= MAX_PAGES:
            break  # malformed-response guard (server caps at page 10)

        page += 1
        url = build_search_url(keyword, page=page, posted_within_days=window)
        try:
            text = fetch_text(url, throttle=THROTTLE)
        except FetchError as exc:
            print(
                f"WARNING: fetch failed for page {page} of '{keyword or '(all)'}': {exc}",
                file=sys.stderr,
                flush=True,
            )
            break

    return offers


def _page_has_stale(page_offers: list[Any], now: datetime,
                    config: dict[str, Any]) -> bool:
    """True when any offer on a page is older than the posting-age window."""
    return any(_is_too_old(offer, now, config) for offer in page_offers)


def _is_too_old(offer: Any, now: datetime, config: dict[str, Any]) -> bool:
    """True when an API offer's postedAt is older than the window.

    Offers with an unparseable or missing postedAt are not treated as
    stale (the deterministic evaluate() pass rejects them as
    posting_date_unknown).
    """
    days = config.get("posted_within_days")
    if days is None:
        return False
    try:
        window = float(days)
    except (TypeError, ValueError):
        return False
    posted = parse_posted((offer or {}).get("postedAt")) if isinstance(offer, dict) else None
    if posted is None:
        return False
    return (now - posted) > timedelta(days=window)


if __name__ == "__main__":
    sys.exit(run())
