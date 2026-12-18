#!/usr/bin/env python3
"""
Validate search-index matching against original RemoteJobDaily website.

This script searches for specific keywords and reports counts to help verify
that the Python implementation matches the original website's behavior.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from remotejobdaily.source import load_snapshot
from remotejobdaily.search_index import search_jobs

def main():
    """Test search for common keywords."""
    html_path = ROOT / "data/raw/remotejobdaily/jobs_snapshot.html"
    shards_dir = ROOT / "data/raw/remotejobdaily/shards"
    
    if not html_path.exists():
        print(f"ERROR: Snapshot not found: {html_path}", file=sys.stderr)
        print("Run 'python scripts/update_jobs.py' first.", file=sys.stderr)
        return 1
    
    data = load_snapshot(html_path)
    
    test_keywords = ["angular", "react", "python"]
    
    print("=" * 70)
    print("SEARCH VALIDATION")
    print("=" * 70)
    print(f"\nSnapshot: {html_path.name}")
    print(f"Total jobs in snapshot: {len(data['jobs']):,}\n")
    
    for keyword in test_keywords:
        print(f"Keyword: '{keyword}'")
        print("-" * 70)
        
        try:
            hits = search_jobs(data, shards_dir, keyword)
            count = len(hits)
            print(f"Python implementation: {count:,} matches")
            
            # Show first few examples
            if hits:
                print(f"\nFirst 5 matches:")
                for i, job in enumerate(hits[:5], 1):
                    title = job.get("t", "N/A")
                    company = job.get("e", "N/A")
                    location = job.get("l", "N/A")
                    print(f"  {i}. {title} @ {company} ({location})")
            
            print()
            
        except FileNotFoundError as exc:
            print(f"ERROR: Shard file not found: {exc}", file=sys.stderr)
            print("Run 'python scripts/update_jobs.py' to download shards.", file=sys.stderr)
            return 1
        except Exception as exc:
            print(f"ERROR: Search failed: {exc}", file=sys.stderr)
            return 1
    
    print("=" * 70)
    print("VALIDATION COMPLETE")
    print("=" * 70)
    print("\nCompare these counts with the original website:")
    print("  https://remotejobdaily.com/jobs")
    print("\nUse the website's search box to verify the counts match.")
    print("\nNote: The Python implementation may differ slightly if:")
    print("  - The website has updated its search index")
    print("  - The website uses different matching rules")
    print("  - Your local shard cache is outdated")
    print()
    
    return 0


if __name__ == "__main__":
    sys.exit(main())
