#!/usr/bin/env python3
"""
jobgether.com collector: fetch, normalize, filter, store, and export.

Honors the collector contract (NAME + run() -> int). The HTML site is
Cloudflare-protected, so this collector uses the site's official public
JSON API (one request per include_keyword, OR logic, newest-first). The
API returns exact postedAt timestamps, so no detail pages are fetched.
Every offer is Full Remote → location "Remote" (user decision). Writes
are atomic; exit codes: 0 = success, 1 = error, 130 = interrupted.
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

# Every offer is Full Remote (user decision); regions come from the
# offer's first geo token, with "Anywhere" = Worldwide.
REMOTE_LOCATION = "Remote"


def _normalize_job(parsed: dict[str, Any]) -> dict[str, Any]:
    """Convert a parsed API offer into the shared job schema.

    Field names match the remotejobdaily schema so the shared
    pipeline.evaluate()/ingest() work unchanged; jobgether-specific extras
    (location_geo, work_format, skills, raw) are kept.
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

    ``now`` overrides the current UTC time used for posting-age decisions;
    it defaults to ``datetime.now(timezone.utc)`` so tests can use a fixed
    clock.
    """
    print("\n" + "=" * 70)
    print("JOB HUNTER — JOBGETHER UPDATE PIPELINE")
    print("=" * 70)

    root = require_root()

    config, include_keywords = load_config(root)
    if config is None:
        return 1

    raw_dir = root / "data" / "raw" / "jobgether"
    processed_dir = root / "data" / "processed"
    db_path = root / "data" / "jobs.sqlite3"

    latest_snapshot_json = raw_dir / "latest.json"
    all_jobs_path = processed_dir / "all_jobs.json"
    keyword_matches_path = processed_dir / "keyword_matches.json"
    shortlist_path = processed_dir / "shortlist.json"
    rejected_path = processed_dir / "rejected_jobs.json"

    now = now or datetime.now(timezone.utc)
    now_iso = now.isoformat()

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

    print_step("E", "Applying deterministic filters...")

    passed_jobs, rejected_jobs, rejection_reasons = apply_filters(
        normalized_jobs,
        lambda job: evaluate_jobgether(job, config, now),
    )

    print_step("E", f"✓ {len(passed_jobs)} jobs passed all filters")
    print_step("E", f"✓ {len(rejected_jobs)} jobs rejected")

    print_step("F", "Deduplicating and updating SQLite database...")

    stats = ingest(normalized_jobs, config, db_path, now)

    print_step("F", f"✓ Inserted {stats['inserted']} new jobs, updated {stats['updated']} existing jobs")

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

    Non-numeric / out-of-range values (0, 91+) return None; the crawl then
    falls back to the stale-offer stop on pages 2+.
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

    ``sort=date`` returns offers newest-first; when posted_within_days is
    within the API's 1-90 range it is sent as the server-side postedWithin
    filter. The API has no total counter: hasMore False or an empty page
    ends the crawl. Raises FetchError only when the *first* page fails
    after retries; later-page failures are logged and end the crawl.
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

    Offers with an unparseable or missing postedAt are not stale (the
    deterministic pass rejects them as posting_date_unknown).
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
