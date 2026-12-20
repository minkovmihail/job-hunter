#!/usr/bin/env python3
"""
RemoteJobDaily collector: fetch, normalize, filter, store, and export.

Implements the collector module contract used by scripts/update_jobs.py:

- NAME: str, the collector name (matches this folder's name)
- run() -> int: entry point returning an exit code (0 = success)

Pipeline steps (A–H):
- A. Fetch latest job data from the site
- B. Refresh search-index shards for configured keywords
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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Shared helper: registers the project root on sys.path (imports src/).
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import _collector_paths  # noqa: F401
from _collector_paths import ROOT

from remotejobdaily.source import (
    fetch_text,
    extract_dataset,
    normalize_job,
    write_json,
    SOURCE_URL,
)
from remotejobdaily.search_index import (
    matching_job_keys,
    query_tokens,
    ensure_query_shards,
)
from remotejobdaily.pipeline import (
    ingest,
    evaluate,
)

NAME = "remotejobdaily"


def print_header(text: str) -> None:
    """Print a formatted section header."""
    print(f"\n{'=' * 70}")
    print(text)
    print('=' * 70)


def print_step(step: str, message: str) -> None:
    """Print a pipeline step."""
    print(f"[{step}] {message}")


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
    print("JOB HUNTER — REMOTEJOBAILY UPDATE PIPELINE")
    print("=" * 70)

    # Load configuration
    config_path = ROOT / "config" / "filters.json"
    if not config_path.exists():
        print(f"ERROR: Config file not found: {config_path}", file=sys.stderr)
        return 1
    
    with config_path.open(encoding="utf-8") as f:
        config = json.load(f)
    
    include_keywords = [str(x).strip() for x in config.get("include_keywords", []) if str(x).strip()]
    
    # Paths
    raw_dir = ROOT / "data" / "raw" / "remotejobdaily"
    shards_dir = raw_dir / "shards"
    processed_dir = ROOT / "data" / "processed"
    db_path = ROOT / "data" / "jobs.sqlite3"
    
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
        html = fetch_text(SOURCE_URL, timeout=30)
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
        
        temp_json = latest_snapshot_json.with_suffix(".tmp")
        write_json(temp_json, data)
        temp_json.replace(latest_snapshot_json)
        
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
                ensure_query_shards(query, shards_dir)
            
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
            index_ids, index_urls = matching_job_keys(normalized_jobs, include_keywords, shards_dir)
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
    
    passed_jobs = []
    rejected_jobs = []
    rejection_reasons = Counter()
    
    for job in normalized_jobs:
        reasons = evaluate(job, config, now, index_ids, index_urls)
        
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
        
        # All normalized jobs
        temp_file = all_jobs_path.with_suffix(".tmp")
        write_json(temp_file, {
            "source": "remotejobdaily",
            "generated_at": now_iso,
            "count": len(normalized_jobs),
            "jobs": normalized_jobs,
        })
        temp_file.replace(all_jobs_path)
        print_step("G", f"  ✓ {all_jobs_path.relative_to(ROOT)}")
        
        # Keyword matches
        temp_file = keyword_matches_path.with_suffix(".tmp")
        write_json(temp_file, {
            "source": "remotejobdaily",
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
            "source": "remotejobdaily",
            "generated_at": now_iso,
            "count": len(passed_jobs),
            "jobs": passed_jobs,
        })
        temp_file.replace(shortlist_path)
        print_step("G", f"  ✓ {shortlist_path.relative_to(ROOT)}")
        
        # Rejected jobs
        temp_file = rejected_path.with_suffix(".tmp")
        write_json(temp_file, {
            "source": "remotejobdaily",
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
    print("  RemoteJobDaily\n")
    
    print(f"Jobs in latest snapshot: {len(jobs_raw):,}")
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


if __name__ == "__main__":
    sys.exit(run())
