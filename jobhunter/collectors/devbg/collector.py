#!/usr/bin/env python3
"""dev.bg collector: fetch, normalize, filter, store, and export.

Honors the collector contract (NAME + run() -> int). dev.bg is WordPress +
WP Job Manager; only the ``s=<keyword>`` search parameter exists on the
site, so all other filters are applied locally (filters.py). Search URLs,
pagination, and card parsing are site-specific — see fetcher.py and
parser.py. Writes are atomic; exit codes: 0 = success, 1 = error,
130 = interrupted.
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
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
from jobhunter.common.storage import ingest
from jobhunter.root import require_root

from jobhunter.common.dates import estimate_posted_at, needs_detail_fetch
from .fetcher import (
    build_detail_url,
    build_search_url,
    parse_total_results,
)
from .parser import (
    parse_detail,
    parse_listing,
    parse_listing_age_days,
)
from .filters import (
    evaluate_devbg,
    keyword_matches,
)

NAME = "devbg"

# Politeness: keep consecutive requests to the site >= 1s apart.
THROTTLE = DomainThrottle(min_interval=1.0)

# Cards rendered per search page (the site's fixed pagination size).
CARDS_PER_PAGE = 20

# Safety cap on pagination per keyword (guards against a malformed
# paginator; real result sets are far smaller).
MAX_PAGES_PER_KEYWORD = 100


def _derive_location_regions(location: str, work_format: str) -> tuple[str, list[str]]:
    """Map a raw dev.bg (location, work_format) to the shared job schema.

    dev.bg exposes no region, so office/hybrid become "<city>, Bulgaria"
    and remote becomes "Remote", both with regions=["Europe"] (user
    decision; the site is Bulgarian). Idempotent.
    """
    if work_format == "remote":
        return "Remote", ["Europe"]
    if location and not location.endswith(", Bulgaria"):
        return f"{location}, Bulgaria", ["Europe"]
    if location:
        return location, ["Europe"]
    return "", []


def _normalize_job(card: dict[str, Any]) -> dict[str, Any]:
    """Convert a parsed listing card into the shared job schema.

    Field names match the jsgurujobs schema so the shared
    pipeline.evaluate()/ingest() work unchanged; devbg-specific extras
    (skills, work_format, posted_text, description, slug) are kept.
    """
    location, regions = _derive_location_regions(
        card.get("location", ""), card.get("work_format", "")
    )
    return {
        "source": NAME,
        "source_id": card.get("source_id"),
        "title": card.get("title", ""),
        "company": card.get("company", ""),
        "url": card.get("url", ""),
        "location": location,
        "category": None,
        "regions": regions,
        "posted_at": card.get("posted_at"),
        "salary_text": card.get("salary_text", ""),
        "salary_value": None,  # site exposes no numeric salary
        "seniority": None,  # site exposes no seniority field
        "contract": card.get("contract", ""),
        "work_format": card.get("work_format", ""),
        "skills": card.get("skills", []),
        "posted_text": card.get("posted_text", ""),
        "description": card.get("description", ""),
        "slug": card.get("slug", ""),
        "raw": card,
    }


def _estimate_posted_at(job: dict[str, Any], now: datetime) -> str | None:
    """Estimate an ISO posted_at from the card's year-less date text.

    Delegates to the shared estimate_posted_at() with this site's date
    parser. Used for jobs unambiguously outside the age window, so stale
    jobs get accurate rejection reasons without a detail-page fetch.
    """
    return estimate_posted_at(job, now, parse_listing_age_days)


def _needs_detail_fetch(job: dict[str, Any], now: datetime) -> bool:
    """True when a collected job needs a detail-page fetch for its date.

    Delegates to the shared needs_detail_fetch() with this site's date
    parser and the pipeline clock. Fetches only when the inferred date
    cannot decide the age window: unknown date, inferred age under one
    day, or unparseable date text.
    """
    return needs_detail_fetch(job, parse_listing_age_days, now=now)


def _resolve_posted_date(job: dict[str, Any]) -> None:
    """Fill job['posted_at'] (and exact metadata) from the detail page.

    Detail dates are date-only, normalized to midnight UTC. Detail values
    only fill gaps in the card's parsed values. Failures are logged and
    skipped (posted_at stays None).
    """
    slug = job.get("slug")
    if not slug:
        return
    try:
        detail_html = fetch_text(build_detail_url(str(slug)), throttle=THROTTLE)
        detail = parse_detail(detail_html)
    except Exception as exc:  # network or parse failure: skip, don't crash
        print(
            f"WARNING: could not fetch detail page for job {slug}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return
    if detail.get("posted_at"):
        job["posted_at"] = detail["posted_at"]
    for key in ("title", "company", "description", "salary_text",
                "skills", "work_format"):
        if detail.get(key) and not job.get(key):
            job[key] = detail[key]
    if detail.get("location") and not job.get("location"):
        job["location"] = detail["location"]
    # Re-derive location/regions from the final values (idempotent;
    # normalizes a location that only became known from the detail page).
    job["location"], job["regions"] = _derive_location_regions(
        job.get("location", ""), job.get("work_format", "")
    )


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
    print("JOB HUNTER — DEV.BG UPDATE PIPELINE")
    print("=" * 70)

    root = require_root()

    config, include_keywords = load_config(root)
    if config is None:
        return 1

    raw_dir = root / "data" / "raw" / "devbg"
    processed_dir = root / "data" / "processed"
    db_path = root / "data" / "jobs.sqlite3"

    latest_snapshot_json = raw_dir / "latest.json"
    all_jobs_path = processed_dir / "all_jobs.json"
    keyword_matches_path = processed_dir / "keyword_matches.json"
    shortlist_path = processed_dir / "shortlist.json"
    rejected_path = processed_dir / "rejected_jobs.json"

    now = now or datetime.now(timezone.utc)
    now_iso = now.isoformat()

    print_step("A", "Fetching dev.bg listings...")

    jobs_by_id: dict[str, dict[str, Any]] = {}
    keyword_match_ids: set[str] = set()
    any_fetch_failed = False

    keywords = include_keywords or [""]
    for keyword in keywords:
        label = keyword or "(all jobs)"
        try:
            cards = _crawl_keyword(keyword, now, config)
        except FetchError as exc:
            # Every retry failed for this keyword: report and continue with
            # the other keywords (the run still produces useful output).
            any_fetch_failed = True
            print_step("A", f"✗ Failed to fetch listing for '{label}': {exc}", file=sys.stderr)
            continue

        found = 0
        for card in cards:
            job_id = str(card.get("source_id") or "")
            if not job_id:
                continue
            keyword_match_ids.add(job_id)
            if job_id not in jobs_by_id:
                jobs_by_id[job_id] = _normalize_job(card)
                found += 1
        print_step("A", f"✓ keyword '{label}': {len(cards)} card(s), {found} new")

    if not jobs_by_id:
        print_step("A", "✗ No jobs collected", file=sys.stderr)
        if any_fetch_failed:
            print("\nAll listing fetches failed; preserving previous outputs.", file=sys.stderr)
            return 1
        print("WARNING: No jobs found for configured keywords.", file=sys.stderr)
        return 1

    normalized_jobs = list(jobs_by_id.values())
    # Newest first by posted date when known (unresolved dates sort last).
    normalized_jobs.sort(key=lambda j: (j.get("posted_at") or "", str(j.get("source_id") or "")))

    # Resolve exact posted dates for ambiguous jobs; estimate dates for the
    # rest so stale jobs get accurate rejection reasons.
    resolved = 0
    for job in normalized_jobs:
        if _needs_detail_fetch(job, now):
            _resolve_posted_date(job)
            if job.get("posted_at"):
                resolved += 1
        elif not job.get("posted_at"):
            job["posted_at"] = _estimate_posted_at(job, now)
    if resolved:
        print_step("A", f"✓ Resolved exact posted dates for {resolved} job(s)")

    # Re-sort after date resolution (newest first, unresolved last).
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
        lambda job: evaluate_devbg(job, config, now),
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
        source_label="dev.bg",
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


def _crawl_keyword(keyword: str, now: datetime, config: dict[str, Any]) -> list[dict[str, Any]]:
    """Fetch listing pages for one keyword; return parsed cards.

    The first request decides the total page count from the results
    counter (20 cards per page). Page 1 may pin featured cards, so it is
    read in full; pages 2+ stop at the first stale card or the final page.
    Raises FetchError only when the *first* page fails after retries;
    later-page failures are logged and end the crawl gracefully.
    """
    url = build_search_url(keyword, page=1)
    html = fetch_text(url, throttle=THROTTLE)  # raises FetchError after retries

    total = parse_total_results(html)
    total_pages = (total + CARDS_PER_PAGE - 1) // CARDS_PER_PAGE if total else None

    cards: list[dict[str, Any]] = []
    page = 1
    while page <= (total_pages or MAX_PAGES_PER_KEYWORD):
        page_cards = parse_listing(html)
        if not page_cards:
            break  # empty page or "Няма резултати" empty state

        cards.extend(page_cards)

        # Only pages 2+ are strictly newest-first (page 1 pins featured
        # jobs), so only they may stop at a stale card.
        if page >= 2 and _page_has_stale(page_cards, now, config):
            break

        if total_pages is not None and page >= total_pages:
            break

        page += 1
        url = build_search_url(keyword, page=page)
        try:
            html = fetch_text(url, throttle=THROTTLE)
        except FetchError as exc:
            print(
                f"WARNING: fetch failed for page {page} of '{keyword or '(all)'}': {exc}",
                file=sys.stderr,
                flush=True,
            )
            break

    return cards


def _page_has_stale(page_cards: list[dict[str, Any]], now: datetime,
                    config: dict[str, Any]) -> bool:
    """True when any card on a page is older than the posting-age window."""
    return any(_is_too_old(card, now, config) for card in page_cards)


def _is_too_old(card: dict[str, Any], now: datetime, config: dict[str, Any]) -> bool:
    """True when a listing card's inferred date is older than the window.

    Cards with an unparseable or missing date are not stale (the
    deterministic pass rejects them as posting_date_unknown).
    """
    days = config.get("posted_within_days")
    if days is None:
        return False
    try:
        window = float(days)
    except (TypeError, ValueError):
        return False
    age_days = parse_listing_age_days(card.get("posted_text") or "", now)
    if age_days is None:
        return False
    return age_days > window


if __name__ == "__main__":
    sys.exit(run())
