#!/usr/bin/env python3
"""
jsgurujobs.com collector: fetch, normalize, filter, store, and export.

Implements the collector module contract used by scripts/update_jobs.py:

- NAME: str, the collector name (matches this folder's name)
- run() -> int: entry point returning an exit code (0 = success)

Site-specific behavior (verified by manual exploration; see fetcher.py and
parser.py docstrings):

- Listing pages at /jobs?search=<keyword>&work_mode=remote&remote_region=worldwide
  are server-rendered HTML, 10 jobs per page, paginated via ?page=N. The
  paginator reports "Showing 1 to 10 of 62 results".
- The site's free-text `search` parameter matches title, company, skills,
  and description text, so each configured include_keyword is searched
  separately (OR logic across keywords) and results are unioned by job ID.
- Fixed request parameters: work_mode=remote and remote_region=worldwide
  (per user decision). The site also exposes country/type parameters, but
  filters.json has no equivalents for them, so they stay unset.
- Job cards carry only a relative posted date ("5 hours ago"). Detail pages
  carry an exact date-only "Posted" value. Jobs whose relative date could
  plausibly fall inside the posted_within_days window ("N hours ago",
  "just now", or unparseable) get one detail-page fetch to resolve the
  exact date; unambiguously stale jobs are not fetched.
- Pagination stops when a card is older than posted_within_days or the
  final page (paginator total) is reached.
- No salary/seniority/company parameters exist on the site, so those
  filters.json properties are applied locally after fetching (filters.py),
  reusing the shared pipeline.evaluate() logic.

Pipeline steps (A–H), mirroring the remotejobdaily collector:
- A. Fetch listing pages per keyword + resolve exact posted dates
- C. Apply keyword matching
- E. Apply deterministic filters
- F. Deduplicate and update SQLite storage
- G. Export JSON outputs atomically
- H. Print run summary

Writes are atomic (temp file → rename); previous outputs are preserved on
failure. Exit codes: 0 = success, 1 = pipeline error, 130 = interrupted.
"""
from __future__ import annotations

import json
import sys
import traceback
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Shared helper: registers the project root on sys.path (imports src/).
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import _collector_paths  # noqa: F401
from _collector_paths import ROOT

from remotejobdaily.pipeline import ingest
from remotejobdaily.source import write_json

# Local modules. update_jobs.py loads collector.py via spec_from_file_location,
# so add this package's directory to sys.path for sibling imports.
_PKG_DIR = str(Path(__file__).resolve().parent)
if _PKG_DIR not in sys.path:
    sys.path.insert(0, _PKG_DIR)

from fetcher import (  # noqa: E402
    FetchError,
    build_detail_url,
    build_search_url,
    fetch_text,
    parse_total_results,
)
from parser import (  # noqa: E402
    parse_detail,
    parse_listing,
    parse_relative_age_days,
)
from filters import (  # noqa: E402
    evaluate_jsgurujobs,
    keyword_matches,
)

NAME = "jsgurujobs"

# Work-format / region parameters fixed for every search request (user
# decision: mirror the example URL; other filters stay local).
WORK_MODE = "remote"
REMOTE_REGION = "worldwide"

# Safety cap on pagination per keyword (guards against a malformed
# paginator; real result sets are far smaller).
MAX_PAGES_PER_KEYWORD = 100


def print_header(text: str) -> None:
    """Print a formatted section header."""
    print(f"\n{'=' * 70}")
    print(text)
    print("=" * 70)


def print_step(step: str, message: str) -> None:
    """Print a pipeline step."""
    print(f"[{step}] {message}")


def _normalize_job(card: dict[str, Any]) -> dict[str, Any]:
    """Convert a parsed listing card into the shared job schema.

    Field names match the remotejobdaily normalized schema (source,
    source_id, title, company, url, location, category, regions,
    posted_at, salary_text, salary_value, seniority, contract, ...) so the
    shared pipeline.evaluate()/ingest() work unchanged. Extra
    jsgurujobs-specific fields (skills, work_format, posted_text,
    description) are kept for downstream consumers.
    """
    return {
        "source": NAME,
        "source_id": card.get("source_id"),
        "title": card.get("title", ""),
        "company": card.get("company", ""),
        "url": card.get("url", ""),
        "location": card.get("location", ""),
        "category": None,
        "regions": card.get("regions", []),
        "posted_at": card.get("posted_at"),
        "salary_text": card.get("salary_text", ""),
        "salary_value": None,  # site exposes no numeric salary
        "seniority": None,  # site exposes no seniority field
        "contract": card.get("contract", ""),
        "work_format": card.get("work_format", ""),
        "skills": card.get("skills", []),
        "posted_text": card.get("posted_text", ""),
        "description": card.get("description", ""),
        "raw": card,
    }


def _estimate_posted_at(job: dict[str, Any], now: datetime) -> str | None:
    """Estimate an ISO posted_at from the card's relative date text.

    Used for jobs whose relative age is unambiguously outside the window
    (age >= 1 day): rather than fetching every stale job's detail page,
    we estimate ``now - age`` (floored to the day, matching the site's
    date-only detail dates). The estimate is only used for accurate
    rejection reasons (outside_posting_age_window vs posting_date_unknown);
    exact dates are still fetched for ambiguous jobs via _resolve_posted_date.
    """
    age = parse_relative_age_days((job.get("posted_text") or "").strip(), now)
    if age is None:
        return None
    estimated = now - timedelta(days=age)
    return estimated.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()


def _needs_detail_fetch(job: dict[str, Any]) -> bool:
    """True when a collected job needs a detail-page fetch for its date.

    The listing card only has a relative date. A job is fetched when the
    relative date cannot decide the age window:

    - posted_at is still None and no relative text exists → unknown date;
    - the relative age is under one day ("5 hours ago", "just now") → the
      exact date could fall inside or outside the window;
    - the relative text is unparseable.

    Unambiguously stale jobs (age >= 1 day) skip the fetch; their
    posted_at is estimated from the relative text instead (accurate enough
    to produce an outside_posting_age_window rejection).
    """
    if job.get("posted_at"):
        return False
    posted_text = (job.get("posted_text") or "").strip()
    if not posted_text:
        return True
    age = parse_relative_age_days(posted_text, datetime.now(timezone.utc))
    if age is None:
        return True
    return age < 1.0


def _resolve_posted_date(job: dict[str, Any]) -> None:
    """Fill job['posted_at'] (and exact metadata) from the detail page.

    Detail dates are date-only ("December 20, 2026"), normalized to
    midnight UTC. Failures are logged and skipped (posted_at stays None).
    """
    job_id = job.get("source_id")
    if not job_id:
        return
    try:
        detail_html = fetch_text(build_detail_url(str(job_id)))
        detail = parse_detail(detail_html)
    except Exception as exc:  # network or parse failure: skip, don't crash
        print(
            f"WARNING: could not fetch detail page for job {job_id}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return
    if detail.get("posted_at"):
        job["posted_at"] = detail["posted_at"]
    for key in ("location", "contract", "salary_text", "work_format", "regions",
                "description", "title", "company"):
        value = detail.get(key)
        if value:
            job[key] = value


def run() -> int:
    """Collector entry point required by the collector contract."""
    try:
        return run_pipeline()
    except KeyboardInterrupt:
        print("\n\nInterrupted by user.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"\n\nFATAL ERROR: {exc}", file=sys.stderr)
        traceback.print_exc()
        return 1


def run_pipeline() -> int:
    """Execute all pipeline steps in order."""
    print("\n" + "=" * 70)
    print("JOB HUNTER — JSGURUJOBS UPDATE PIPELINE")
    print("=" * 70)

    # Load configuration
    config_path = ROOT / "config" / "filters.json"
    if not config_path.exists():
        print(f"ERROR: Config file not found: {config_path}", file=sys.stderr)
        return 1

    with config_path.open(encoding="utf-8") as f:
        config = json.load(f)

    include_keywords = [
        str(x).strip() for x in config.get("include_keywords", []) if str(x).strip()
    ]

    # Paths
    raw_dir = ROOT / "data" / "raw" / "jsgurujobs"
    processed_dir = ROOT / "data" / "processed"
    db_path = ROOT / "data" / "jobs.sqlite3"

    # Output files
    latest_snapshot_json = raw_dir / "latest.json"
    all_jobs_path = processed_dir / "all_jobs.json"
    keyword_matches_path = processed_dir / "keyword_matches.json"
    shortlist_path = processed_dir / "shortlist.json"
    rejected_path = processed_dir / "rejected_jobs.json"

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()

    # -------------------------------------------------------------------------
    # STEP A: Fetch listings (one search request per keyword, OR logic)
    # -------------------------------------------------------------------------
    print_step("A", "Fetching jsgurujobs listings...")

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
        if _needs_detail_fetch(job):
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
    temp_json = latest_snapshot_json.with_suffix(".tmp")
    write_json(temp_json, snapshot_payload)
    temp_json.replace(latest_snapshot_json)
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

    passed_jobs = []
    rejected_jobs = []
    rejection_reasons: Counter = Counter()

    for job in normalized_jobs:
        reasons = evaluate_jsgurujobs(job, config, now)
        if reasons:
            rejected_jobs.append({**job, "_rejection_reasons": reasons})
            rejection_reasons.update(reasons)
        else:
            passed_jobs.append(job)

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

        # All normalized jobs
        temp_file = all_jobs_path.with_suffix(".tmp")
        write_json(temp_file, {
            "source": NAME,
            "generated_at": now_iso,
            "count": len(normalized_jobs),
            "jobs": normalized_jobs,
        })
        temp_file.replace(all_jobs_path)
        print_step("G", f"  ✓ {all_jobs_path.relative_to(ROOT)}")

        # Keyword matches
        temp_file = keyword_matches_path.with_suffix(".tmp")
        write_json(temp_file, {
            "source": NAME,
            "generated_at": now_iso,
            "keywords": include_keywords,
            "count": len(keyword_match_jobs),
            "jobs": keyword_match_jobs,
        })
        temp_file.replace(keyword_matches_path)
        print_step("G", f"  ✓ {keyword_matches_path.relative_to(ROOT)}")

        # Shortlist (passed filters)
        temp_file = shortlist_path.with_suffix(".tmp")
        write_json(temp_file, {
            "source": NAME,
            "generated_at": now_iso,
            "count": len(passed_jobs),
            "jobs": passed_jobs,
        })
        temp_file.replace(shortlist_path)
        print_step("G", f"  ✓ {shortlist_path.relative_to(ROOT)}")

        # Rejected jobs
        temp_file = rejected_path.with_suffix(".tmp")
        write_json(temp_file, {
            "source": NAME,
            "generated_at": now_iso,
            "count": len(rejected_jobs),
            "jobs": rejected_jobs,
        })
        temp_file.replace(rejected_path)
        print_step("G", f"  ✓ {rejected_path.relative_to(ROOT)}")

    except Exception as exc:
        print_step("G", f"✗ Export failed: {exc}", file=sys.stderr)
        return 1

    # -------------------------------------------------------------------------
    # STEP H: Print summary
    # -------------------------------------------------------------------------
    print("\n" + "=" * 70)
    print("JOB UPDATE COMPLETE")
    print("=" * 70)

    print("\nSource:")
    print("  jsgurujobs.com\n")

    print(f"Jobs collected: {len(normalized_jobs):,}")
    print(f"New jobs discovered: {stats['inserted']:,}")
    print(f"Existing jobs updated: {stats['updated']:,}")
    print(f"Total jobs stored: {stats['inserted'] + stats['updated']:,}\n")

    print("Keyword matching:")
    print(f"  Configured keywords: {', '.join(include_keywords) if include_keywords else '(none)'}")
    print(f"  Keyword matches: {len(keyword_match_jobs):,}\n")

    print("Deterministic filtering:")
    print(f"  Passed: {len(passed_jobs):,}")
    print(f"  Rejected: {len(rejected_jobs):,}")

    if rejection_reasons:
        print("\nTop rejection reasons:")
        for reason, count in rejection_reasons.most_common(5):
            print(f"  - {reason}: {count:,}")

    print("\nExports:")
    print(f"  - {latest_snapshot_json.relative_to(ROOT)}")
    print(f"  - {all_jobs_path.relative_to(ROOT)}")
    print(f"  - {keyword_matches_path.relative_to(ROOT)}")
    print(f"  - {shortlist_path.relative_to(ROOT)}")
    print(f"  - {rejected_path.relative_to(ROOT)}")

    print("\n" + "=" * 70)
    print("Run complete. Review exports above for next steps.")
    print("=" * 70 + "\n")

    return 0


def _crawl_keyword(keyword: str, now: datetime, config: dict[str, Any]) -> list[dict[str, Any]]:
    """Fetch listing pages for one keyword; return parsed cards.

    Site-specific pagination logic:

    - The first request decides the total page count from the paginator
      ("Showing 1 to 10 of 62 results"); 10 cards per page.
    - The site lists newest-first, so pagination stops at the first card
      whose relative date is older than posted_within_days (every later
      card is older too) or after the final page.
    - Pages beyond the last render a "No jobs found" empty state with zero
      cards, which also ends the crawl.

    Raises FetchError only when the *first* page fails after retries;
    later-page failures are logged and end the crawl gracefully.
    """
    url = build_search_url(keyword, work_mode=WORK_MODE, remote_region=REMOTE_REGION, page=1)
    html = fetch_text(url)  # raises FetchError after 3 attempts

    total = parse_total_results(html)
    total_pages = (total + 9) // 10 if total else None

    cards: list[dict[str, Any]] = []
    page = 1
    while page <= (total_pages or MAX_PAGES_PER_KEYWORD):
        page_cards = parse_listing(html)
        if not page_cards:
            break  # empty page or "No jobs found" empty state

        stop = False
        for card in page_cards:
            cards.append(card)
            if _is_too_old(card, now, config):
                stop = True
                break
        if stop:
            break

        if total_pages is not None and page >= total_pages:
            break

        page += 1
        url = build_search_url(keyword, work_mode=WORK_MODE, remote_region=REMOTE_REGION, page=page)
        try:
            html = fetch_text(url)
        except FetchError as exc:
            print(
                f"WARNING: fetch failed for page {page} of '{keyword or '(all)'}': {exc}",
                file=sys.stderr,
                flush=True,
            )
            break

    return cards


def _is_too_old(card: dict[str, Any], now: datetime, config: dict[str, Any]) -> bool:
    """True when a listing card's relative date is older than the window.

    Cards with an unparseable or missing date are not treated as stale (the
    deterministic evaluate() pass rejects them as posting_date_unknown).
    """
    days = config.get("posted_within_days")
    if days is None:
        return False
    try:
        window = float(days)
    except (TypeError, ValueError):
        return False
    age_days = parse_relative_age_days(card.get("posted_text") or "", now)
    if age_days is None:
        return False
    return age_days > window


if __name__ == "__main__":
    sys.exit(run())
