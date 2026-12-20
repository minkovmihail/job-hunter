#!/usr/bin/env python3
"""
Second-stage location evaluator: independent from the update_jobs.py pipeline.

Thin CLI entry point: the pipeline itself lives in the ``src.evalpipeline``
package (config, downloader, extractor, browser, ai, evaluate, export).
This script keeps the original command-line interface unchanged.

Reads the existing shortlist, downloads the detailed job descriptions
concurrently (ThreadPoolExecutor), saves them, and then evaluates each
description sequentially with the AI model configured in config/llm.json.

The AI's ONLY job is to identify location / residency / employment-country /
work-authorization restrictions in the detailed description that conflict
with the configured location preferences (config/filters.json).
No CV comparison, no suitability scoring, no skill extraction.

Phases:
  1. PHASE 1 — download descriptions concurrently, save to disk.
  2. PHASE 2 — AI location evaluation, strictly sequential, one job at a time.

Never fetches RemoteJobDaily, never re-runs filtering, never modifies
shortlist.json.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.evalpipeline.ai import AIClient
from src.evalpipeline.config import (
    AIConfigError,
    load_location_preferences,
    resolve_ai_config,
)
from src.evalpipeline.downloader import phase_download
from src.evalpipeline.evaluate import phase_evaluate
from src.evalpipeline.export import export_decisions
from src.evalpipeline.utils import job_key, load_json


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download job descriptions and evaluate location restrictions with AI.",
    )
    parser.add_argument("--input", default=str(ROOT / "data" / "processed" / "shortlist.json"),
                        help="Path to the shortlist JSON (default: data/processed/shortlist.json)")
    parser.add_argument("--output-dir", default=str(ROOT / "data" / "processed"),
                        help="Directory for all outputs (default: data/processed)")
    parser.add_argument("--workers", type=int, default=8,
                        help="Number of download worker threads (default: 8)")
    parser.add_argument("--refresh", action="store_true",
                        help="Force re-download of all descriptions")
    parser.add_argument("--skip-download", action="store_true",
                        help="Skip downloading; evaluate previously saved descriptions")
    parser.add_argument("--reevaluate", action="store_true",
                        help="Force AI re-evaluation even when a cached evaluation exists")
    parser.add_argument("--config", default=str(ROOT / "config" / "filters.json"),
                        help="Path to filters config (default: config/filters.json)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    input_path = Path(args.input)
    out_dir = Path(args.output_dir)
    config_path = Path(args.config)

    print("=" * 70)
    print("JOB HUNTER — LOCATION RESTRICTION EVALUATOR (STAGE 2)")
    print("=" * 70)

    # Load shortlist (read-only; never modified).
    data = load_json(input_path)
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        print(f"ERROR: invalid shortlist file: {input_path}", file=sys.stderr)
        return 1
    jobs = data["jobs"]
    if not jobs:
        print("Shortlist is empty; nothing to do.")
        return 0
    print(f"\nLoaded {len(jobs)} jobs from {input_path}")

    # Load location preferences.
    config = load_json(config_path)
    if not isinstance(config, dict):
        print(f"ERROR: invalid config file: {config_path}", file=sys.stderr)
        return 1
    prefs = load_location_preferences(config)
    if not prefs["locations"] and not prefs["regions"]:
        print("WARNING: no location preferences configured; all evaluations will be uncertain.")
    print(f"Location preferences: locations={prefs['locations'] or '(none)'} "
          f"regions={prefs['regions'] or '(none)'}")

    descriptions_path = out_dir / "job_descriptions.json"
    report_path = out_dir / "description_download_report.json"
    evaluations_path = out_dir / "location_evaluations.json"

    # Load existing descriptions for caching.
    existing_desc: dict[str, dict[str, Any]] = {}
    existing = load_json(descriptions_path)
    if isinstance(existing, dict):
        for rec in existing.get("descriptions") or []:
            if isinstance(rec, dict):
                existing_desc[job_key(rec)] = rec

    # ---- Phase 1: download ----
    if args.skip_download:
        print("\nPHASE 1: DOWNLOADING DESCRIPTIONS — skipped (--skip-download)")
        descriptions = existing_desc
    else:
        descriptions = phase_download(
            jobs, args.workers, args.refresh, existing_desc,
            descriptions_path, report_path,
        )

    downloadable = {
        k: v for k, v in descriptions.items()
        if v.get("download_status") in ("success", "cached")
    }
    if not downloadable:
        print("\nNo successfully downloaded descriptions; nothing to evaluate.",
              file=sys.stderr)
        return 1

    # ---- Resolve AI configuration ----
    try:
        ai_config = resolve_ai_config(ROOT)
    except AIConfigError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        print("Cannot evaluate without the configured AI model.", file=sys.stderr)
        return 1

    client = AIClient(ai_config)

    # ---- Phase 2: sequential evaluation ----
    evaluations = phase_evaluate(
        jobs, downloadable, prefs, evaluations_path, args.reevaluate, client,
    )

    # ---- Exports ----
    paths = export_decisions(jobs, downloadable, evaluations, out_dir)

    # ---- Summary ----
    compatible = sum(1 for e in evaluations.values() if e.get("decision") == "compatible")
    incompatible = sum(1 for e in evaluations.values() if e.get("decision") == "incompatible")
    uncertain = sum(1 for e in evaluations.values()
                    if e.get("status") == "evaluated" and e.get("decision") == "uncertain")
    ai_errors = sum(1 for e in evaluations.values() if e.get("status") == "error")
    no_desc = sum(1 for e in evaluations.values() if e.get("status") == "no_description")

    n_evaluable = len(evaluable_count(descriptions))
    print(f"\n[{n_evaluable}/{n_evaluable}] Evaluation complete")
    print(f"\nCompatible: {compatible}")
    print(f"Incompatible: {incompatible}")
    print(f"Uncertain: {uncertain}")
    print(f"AI errors: {ai_errors}")
    if no_desc:
        print(f"Missing descriptions: {no_desc}")

    print("\nOutput files:")
    print(f"  - {descriptions_path}")
    print(f"  - {report_path}")
    print(f"  - {evaluations_path}")
    print(f"  - {paths['approved']}")
    print(f"  - {paths['rejected']}")
    print(f"  - {paths['review']}")
    print("\n" + "=" * 70)
    print("Stage 2 complete. Review location_review.json for uncertain/error cases.")
    print("=" * 70)
    return 0


def evaluable_count(descriptions: dict[str, dict[str, Any]]) -> list[str]:
    return [k for k, v in descriptions.items()
            if v.get("download_status") in ("success", "cached")]


if __name__ == "__main__":
    sys.exit(main())