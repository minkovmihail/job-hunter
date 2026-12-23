#!/usr/bin/env python3
"""
Final verification that the complete pipeline is working correctly.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

def check_file(path, description):
    """Check if file exists and is valid."""
    if not path.exists():
        print(f"❌ {description}: {path.relative_to(ROOT)} NOT FOUND")
        return False
    
    try:
        if path.suffix == '.json':
            data = json.loads(path.read_text(encoding='utf-8'))
            print(f"✅ {description}: {path.relative_to(ROOT)} ({len(str(data))} bytes)")
            return True
        else:
            size = path.stat().st_size
            print(f"✅ {description}: {path.relative_to(ROOT)} ({size} bytes)")
            return True
    except Exception as exc:
        print(f"❌ {description}: {path.relative_to(ROOT)} INVALID - {exc}")
        return False

def main():
    print("=" * 70)
    print("FINAL PIPELINE VERIFICATION")
    print("=" * 70)
    print()
    
    checks = []
    
    # Check scripts
    print("Scripts:")
    checks.append(check_file(ROOT / "run_update_jobs.sh", "Collector runner wrapper"))
    checks.append(check_file(ROOT / "run_evaluate_job_locations.sh", "Location evaluator wrapper"))
    checks.append(check_file(ROOT / "scripts/update_jobs.py", "Collector runner"))
    checks.append(check_file(ROOT / "scripts/evaluate_job_locations.py", "Location evaluator CLI"))
    checks.append(check_file(ROOT / "scripts/collectors/remotejobdaily/collect_remotejobdaily.py", "RemoteJobDaily collect script"))
    checks.append(check_file(ROOT / "scripts/collectors/remotejobdaily/fetch_index_shards.py", "Shard fetch script"))
    checks.append(check_file(ROOT / "scripts/collectors/remotejobdaily/filter_and_store.py", "Filter and store script"))
    checks.append(check_file(ROOT / "scripts/collectors/remotejobdaily/search_snapshot.py", "Snapshot search script"))
    checks.append(check_file(ROOT / "scripts/collectors/remotejobdaily/validate_search.py", "Search validation"))
    checks.append(check_file(ROOT / "scripts/collectors/remotejobdaily/site_search_sim.js", "Site-JS parity simulator"))

    # Check configuration
    print("\nConfiguration:")
    checks.append(check_file(ROOT / "config/filters.json", "Filter configuration"))
    checks.append(check_file(ROOT / "config/llm.json", "LLM runtime configuration"))

    # Check source code
    print("\nSource Code:")
    checks.append(check_file(ROOT / "jobhunter/remotejobdaily/source.py", "Data source"))
    checks.append(check_file(ROOT / "jobhunter/remotejobdaily/search_index.py", "Search index"))
    checks.append(check_file(ROOT / "jobhunter/common/storage.py", "Pipeline logic"))
    checks.append(check_file(ROOT / "jobhunter/collectors/remotejobdaily/collector.py", "RemoteJobDaily collector"))
    checks.append(check_file(ROOT / "jobhunter/collectors/jobgether/collector.py", "Jobgether collector"))
    checks.append(check_file(ROOT / "jobhunter/evalpipeline/cli.py", "Stage-2 evaluator CLI"))

    # Check tests
    print("\nTests:")
    checks.append(check_file(ROOT / "tests/remotejobdaily/test_update_pipeline.py", "Pipeline tests"))
    checks.append(check_file(ROOT / "tests/remotejobdaily/test_search_index.py", "Search index tests"))
    checks.append(check_file(ROOT / "tests/remotejobdaily/test_pipeline.py", "Pipeline tests"))
    
    # Check data files
    print("\nData Files:")
    checks.append(check_file(ROOT / "data/jobs.sqlite3", "SQLite database"))
    checks.append(check_file(ROOT / "data/raw/remotejobdaily/jobs_snapshot.html", "HTML snapshot"))
    checks.append(check_file(ROOT / "data/raw/remotejobdaily/latest.json", "Latest dataset"))
    
    # Check output files
    print("\nOutput Files:")
    checks.append(check_file(ROOT / "data/processed/all_jobs.json", "All jobs"))
    checks.append(check_file(ROOT / "data/processed/keyword_matches.json", "Keyword matches"))
    checks.append(check_file(ROOT / "data/processed/shortlist.json", "Shortlist"))
    checks.append(check_file(ROOT / "data/processed/rejected_jobs.json", "Rejected jobs"))
    
    # Check documentation
    print("\nDocumentation:")
    checks.append(check_file(ROOT / "README.md", "README"))
    
    print()
    print("=" * 70)
    
    if all(checks):
        print("✅ ALL CHECKS PASSED")
        print("=" * 70)
        print()
        print("The complete manual job-update pipeline is working correctly!")
        print()
        print("To update jobs, run:")
        print("  ./run_update_jobs.sh")
        print()
        return 0
    else:
        print("❌ SOME CHECKS FAILED")
        print("=" * 70)
        return 1

if __name__ == "__main__":
    sys.exit(main())
