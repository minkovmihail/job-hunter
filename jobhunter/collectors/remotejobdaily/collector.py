#!/usr/bin/env python3
"""
RemoteJobDaily collector: fetch, normalize, filter, store, and export.

Implements the collector module contract used by scripts/update_jobs.py:

- NAME: str, the collector name (matches this folder's name)
- run() -> int: entry point returning an exit code (0 = success)

Pipeline steps (A–H):
- A. Fetch latest job data from the site
- B. Refresh search-index shards for configured keywords (always re-downloaded)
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
from datetime import datetime, timezone

from jobhunter.common.http import DomainThrottle, fetch_text
from jobhunter.common.json_io import write_json
from jobhunter.common.pipeline import (
    apply_filters,
    export_jobs,
    load_config,
    print_step,
    print_summary,
    run_collector,
)
from jobhunter.common.storage import (
    ingest,
    evaluate,
)
from jobhunter.remotejobdaily.source import (
    extract_dataset,
    normalize_job,
    SOURCE_URL,
)
from jobhunter.remotejobdaily.search_index import (
    matching_job_keys,
    query_tokens,
    ensure_query_shards,
)
from jobhunter.root import require_root

NAME = "remotejobdaily"

# Politeness: keep consecutive requests to the site >= 1s apart.
THROTTLE = DomainThrottle(min_interval=1.0)


def run() -> int:
    """Collector entry point required by the collector contract."""
    return run_collector(run_pipeline)


def run_pipeline() -> int:
    """Execute all pipeline steps in order."""
    print("\n" + "=" * 70)
    print("JOB HUNTER — REMOTEJOBAILY UPDATE PIPELINE")
    print("=" * 70)

    root = require_root()

    config, include_keywords = load_config(root)
    if config is None:
        return 1

    # Paths
    raw_dir = root / "data" / "raw" / "remotejobdaily"
    shards_dir = raw_dir / "shards"
    processed_dir = root / "data" / "processed"
    db_path = root / "data" / "jobs.sqlite3"

    # Output files
    latest_snapshot_html = raw_dir / "jobs_snapshot.html"
    latest_snapshot_json = raw_dir / "latest.json"
    all_jobs_path = processed_dir / "all_jobs.json"
    keyword_matches_path = processed_dir / "keyword_matches.json"
    shortlist_path = processed_dir / "shortlist.json"
    rejected_path = processed_dir / "rejected_jobs.json"

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()

    # -------------------------------------------------------------------------
    # STEP A: Fetch latest data
    # -------------------------------------------------------------------------
    print_step("A", "Fetching latest RemoteJobDaily jobs page...")

    try:
        html = fetch_text(SOURCE_URL, timeout=30, throttle=THROTTLE)
        data = extract_dataset(html)
        jobs_raw = data.get("jobs", [])

        if not jobs_raw:
            print("WARNING: No jobs found in fetched page.", file=sys.stderr)
            return 1

        # Normalize before writing snapshots to ensure data integrity
        normalized_jobs = []
        for raw_job in jobs_raw:
            try:
                normalized = normalize_job(raw_job, data)
                normalized_jobs.append(normalized)
            except Exception as exc:
                print(f"WARNING: Failed to normalize job {raw_job.get('n', 'unknown')}: {exc}", file=sys.stderr)

        if not normalized_jobs:
            print("WARNING: Failed to normalize any jobs.", file=sys.stderr)
            return 1

        # Save HTML and JSON snapshots atomically after successful normalization
        raw_dir.mkdir(parents=True, exist_ok=True)
        temp_html = latest_snapshot_html.with_suffix(".tmp")
        temp_html.write_text(html, encoding="utf-8")
        temp_html.replace(latest_snapshot_html)

        write_json(latest_snapshot_json, data)

        print_step("A", f"✓ Fetched {len(jobs_raw)} jobs from {SOURCE_URL}")

    except Exception as exc:
        print_step("A", f"✗ Failed to fetch or parse page: {exc}", file=sys.stderr)
        print("\nPreserving previous snapshot files.", file=sys.stderr)
        return 1

    # -------------------------------------------------------------------------
    # STEP B: Refresh search index
    # -------------------------------------------------------------------------
    print_step("B", "Refreshing search-index shards...")

    if include_keywords:
        try:
            for query in include_keywords:
                tokens = query_tokens(query)
                if not tokens:
                    continue
                # Always re-download shards: the site's word index grows with
                # every new posting, and a stale cache would silently drop
                # keyword matches for new jobs (old runs must never leak in).
                ensure_query_shards(query, shards_dir, refresh=True)

            print_step("B", f"✓ Search-index shards ready for {len(include_keywords)} keyword(s)")
        except Exception as exc:
            print_step("B", f"✗ Failed to download search-index shards: {exc}", file=sys.stderr)
            print("\nCannot continue without complete search data.", file=sys.stderr)
            return 1
    else:
        print_step("B", "No include keywords configured; skipping shard refresh")

    # -------------------------------------------------------------------------
    # STEP C: Apply keyword matching
    # -------------------------------------------------------------------------
    print_step("C", "Applying keyword matching...")

    index_ids, index_urls = (set(), set())
    keyword_match_jobs = []

    if include_keywords:
        try:
            index_ids, index_urls = matching_job_keys(
                normalized_jobs, include_keywords, shards_dir, refresh=True
            )
            print_step("C", f"✓ Found {len(index_ids)} posting IDs and {len(index_urls)} URLs matching keywords")

            # Identify keyword-matched jobs
            for job in normalized_jobs:
                source_id = job.get("source_id")
                url = str(job.get("url") or "").strip().rstrip("/")

                is_match = (
                    (source_id is not None and str(source_id) in index_ids) or
                    (url and url in index_urls)
                )

                if is_match:
                    keyword_match_jobs.append(job)

            print_step("C", f"✓ {len(keyword_match_jobs)} jobs match configured keywords")

        except Exception as exc:
            print_step("C", f"✗ Keyword matching failed: {exc}", file=sys.stderr)
            return 1
    else:
        print_step("C", "No include keywords configured; all jobs treated as keyword matches")
        keyword_match_jobs = normalized_jobs

    # -------------------------------------------------------------------------
    # STEP E: Apply deterministic filters
    # -------------------------------------------------------------------------
    print_step("E", "Applying deterministic filters...")

    passed_jobs, rejected_jobs, rejection_reasons = apply_filters(
        normalized_jobs,
        lambda job: evaluate(job, config, now, index_ids, index_urls),
    )

    print_step("E", f"✓ {len(passed_jobs)} jobs passed all filters")
    print_step("E", f"✓ {len(rejected_jobs)} jobs rejected")

    # -------------------------------------------------------------------------
    # STEP F: Deduplicate and update storage
    # -------------------------------------------------------------------------
    print_step("F", "Deduplicating and updating SQLite database...")

    stats = ingest(
        normalized_jobs,
        config,
        db_path,
        now,
        index_match_ids=index_ids,
        index_match_urls=index_urls,
    )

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
        source_label="RemoteJobDaily",
        collected_label="Jobs in latest snapshot",
        collected=len(jobs_raw),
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


if __name__ == "__main__":
    sys.exit(run())