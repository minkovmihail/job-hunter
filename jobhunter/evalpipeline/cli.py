"""Stage-2 CLI: shortlist input, description download, AI evaluation.

The repo root (config/, data/) is resolved from the ``JOB_HUNTER_ROOT``
environment variable (see :mod:`jobhunter.root`), so the pipeline works
from any working directory once the package is installed.

Exit codes:
  0  evaluation completed
  1  input/config error, no downloadable descriptions, or AI config error
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

from jobhunter.common.jobs import job_key
from jobhunter.common.json_io import load_json
from jobhunter.root import ENV_VAR, RootError, require_root

from .ai import AIClient
from .config import (
    AIConfigError,
    load_candidate_profile,
    load_location_preferences,
    resolve_ai_config,
)
from .downloader import phase_download
from .evaluate import phase_evaluate
from .export import export_decisions
from .report import write_html_report


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Build the stage-2 argument parser (CLI contract preserved).

    Default paths are derived from the repo root when JOB_HUNTER_ROOT is
    set; without it, defaults are relative to the current directory so
    --help and explicit-path usage still work.
    """
    root = require_root() if os.environ.get(ENV_VAR) else Path()
    parser = argparse.ArgumentParser(
        description="Download job descriptions and evaluate location restrictions with AI.",
    )
    parser.add_argument("--input", default=str(root / "data" / "processed" / "shortlist.json"),
                        help="Path to the shortlist JSON (default: data/processed/shortlist.json)")
    parser.add_argument("--output-dir", default=str(root / "data" / "processed"),
                        help="Directory for all outputs (default: data/processed)")
    parser.add_argument("--workers", type=int, default=8,
                        help="Number of download worker threads (default: 8)")
    parser.add_argument("--refresh", action="store_true",
                        help="Force re-download of all descriptions")
    parser.add_argument("--skip-download", action="store_true",
                        help="Skip downloading; evaluate previously saved descriptions")
    parser.add_argument("--reevaluate", action="store_true",
                        help="Force AI re-evaluation even when a cached evaluation exists")
    parser.add_argument("--config", default=str(root / "config" / "filters.json"),
                        help="Path to filters config (default: config/filters.json)")
    parser.add_argument("--llm-config", default=str(root / "config" / "llm.json"),
                        help="Path to LLM config (default: config/llm.json)")
    parser.add_argument("--no-html", action="store_true",
                        help="Skip generating the results.html report")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(argv)
        root = require_root()
    except RootError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except SystemExit as exc:
        # argparse exits on --help or bad args; propagate its code.
        code = exc.code
        return int(code) if isinstance(code, int) else 2

    input_path = Path(args.input)
    out_dir = Path(args.output_dir)
    config_path = Path(args.config)
    llm_config_path = Path(args.llm_config)

    print("=" * 70)
    print("JOB HUNTER — AI EVALUATOR (STAGE 2)")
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
        ai_config = resolve_ai_config(root, llm_config_path)
    except AIConfigError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        print("Cannot evaluate without the configured AI model.", file=sys.stderr)
        return 1

    # Candidate languages + profile description (stage-2 check knobs).
    try:
        profile = load_candidate_profile(ai_config)
    except AIConfigError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 1
    if not profile["languages"]:
        print("WARNING: no languages configured; language checks will be uncertain.")
    if not profile["profile_description"]:
        print("WARNING: no candidate profile description configured; "
              "profile-fit checks will be uncertain.")
    print(f"Candidate languages: {profile['languages'] or '(none)'}")
    if profile["profile_description"]:
        profile_text = profile["profile_description"]
        if len(profile_text) > 120:
            profile_text = profile_text[:117] + "..."
        print(f"Candidate profile: {profile_text}")

    client = AIClient(ai_config)

    # ---- Phase 2: sequential evaluation ----
    evaluations = phase_evaluate(
        jobs, downloadable, prefs, evaluations_path, args.reevaluate, client,
        profile,
    )

    # ---- Exports ----
    paths = export_decisions(jobs, downloadable, evaluations, out_dir)

    # ---- HTML report ----
    html_path = None
    if args.no_html:
        print("\nHTML report: skipped (--no-html)")
    else:
        html_path = write_html_report(out_dir)
        print(f"\nHTML report: {html_path}")

    # ---- Summary ----
    compatible = sum(1 for e in evaluations.values() if e.get("decision") == "compatible")
    incompatible = sum(1 for e in evaluations.values() if e.get("decision") == "incompatible")
    uncertain = sum(1 for e in evaluations.values()
                    if e.get("status") == "evaluated" and e.get("decision") == "uncertain")
    ai_errors = sum(1 for e in evaluations.values() if e.get("status") == "error")
    no_desc = sum(1 for e in evaluations.values() if e.get("status") == "no_description")

    n_evaluable = sum(1 for v in descriptions.values()
                      if v.get("download_status") in ("success", "cached"))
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
    if html_path:
        print(f"  - {html_path}")
    print("\n" + "=" * 70)
    print("Stage 2 complete. Review location_review.json for uncertain/error cases.")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    sys.exit(main())
