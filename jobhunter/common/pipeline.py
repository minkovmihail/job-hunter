"""Shared collector pipeline scaffolding.

The pieces every collector needs, so each collector.py only contains its
site-specific steps: ``print_step``, ``run_collector`` (exception → exit
code mapping), ``load_config``, ``apply_filters``, ``export_jobs`` (STEP
G) and ``print_summary`` (STEP H). Console output is shared; labels and
counts are parameters.
"""
from __future__ import annotations

import json
import sys
import traceback
from collections import Counter
from pathlib import Path
from typing import Any, Callable

from jobhunter.root import RootError

from .json_io import write_json


def print_step(step: str, message: str, **kwargs: Any) -> None:
    """Print a pipeline step."""
    print(f"[{step}] {message}", **kwargs)


def run_collector(run_pipeline: Callable[[], int]) -> int:
    """Run ``run_pipeline()`` mapping exceptions to exit codes."""
    try:
        return run_pipeline()
    except KeyboardInterrupt:
        print("\n\nInterrupted by user.", file=sys.stderr)
        return 130
    except RootError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"\n\nFATAL ERROR: {exc}", file=sys.stderr)
        traceback.print_exc()
        return 1


def load_config(root: Path) -> tuple[dict[str, Any] | None, list[str]]:
    """Load config/filters.json under ``root``.

    Returns ``(config, include_keywords)``; ``config`` is None when the
    file is missing (the ERROR message is already printed).
    """
    config_path = root / "config" / "filters.json"
    if not config_path.exists():
        print(f"ERROR: Config file not found: {config_path}", file=sys.stderr)
        return None, []
    with config_path.open(encoding="utf-8") as f:
        config = json.load(f)
    include_keywords = [
        str(x).strip() for x in config.get("include_keywords", []) if str(x).strip()
    ]
    return config, include_keywords


def apply_filters(jobs: list[dict[str, Any]],
                  evaluate: Callable[[dict[str, Any]], list[str]]
                  ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], Counter]:
    """Deterministic filter pass: split into (passed, rejected, reasons).

    ``evaluate`` maps one job to its rejection reasons (empty = passed);
    rejected jobs carry their reasons under ``_rejection_reasons``.
    """
    passed_jobs: list[dict[str, Any]] = []
    rejected_jobs: list[dict[str, Any]] = []
    rejection_reasons: Counter = Counter()
    for job in jobs:
        reasons = evaluate(job)
        if reasons:
            rejected_jobs.append({**job, "_rejection_reasons": reasons})
            rejection_reasons.update(reasons)
        else:
            passed_jobs.append(job)
    return passed_jobs, rejected_jobs, rejection_reasons


def export_jobs(root: Path, source: str, now_iso: str,
                exports: list[tuple[Path, list[dict[str, Any]], dict[str, Any] | None]]
                ) -> None:
    """Write one export payload per entry (STEP G), printing each path.

    ``exports`` is a list of (path, jobs, extra_fields); ``extra_fields``
    (e.g. ``{"keywords": [...]}``) is merged into the payload between
    ``generated_at`` and ``count``.
    """
    for path, jobs, extra in exports:
        payload: dict[str, Any] = {"source": source, "generated_at": now_iso}
        if extra:
            payload.update(extra)
        payload["count"] = len(jobs)
        payload["jobs"] = jobs
        write_json(path, payload)
        print_step("G", f"  ✓ {path.relative_to(root)}")


def print_summary(root: Path, source_label: str, collected_label: str,
                  collected: int, stats: dict[str, int],
                  include_keywords: list[str], keyword_matches: int,
                  passed_jobs: list[dict[str, Any]],
                  rejected_jobs: list[dict[str, Any]],
                  rejection_reasons: Counter,
                  export_paths: list[Path]) -> None:
    """Print the STEP H run summary (identical layout for every collector)."""
    print("\n" + "=" * 70)
    print("JOB UPDATE COMPLETE")
    print("=" * 70)

    print("\nSource:")
    print(f"  {source_label}\n")

    print(f"{collected_label}: {collected:,}")
    print(f"New jobs discovered: {stats['inserted']:,}")
    print(f"Existing jobs updated: {stats['updated']:,}")
    print(f"Total jobs stored: {stats['inserted'] + stats['updated']:,}\n")

    print("Keyword matching:")
    print(f"  Configured keywords: {', '.join(include_keywords) if include_keywords else '(none)'}")
    print(f"  Keyword matches: {keyword_matches:,}\n")

    print("Deterministic filtering:")
    print(f"  Passed: {len(passed_jobs):,}")
    print(f"  Rejected: {len(rejected_jobs):,}")

    if rejection_reasons:
        print("\nTop rejection reasons:")
        for reason, count in rejection_reasons.most_common(5):
            print(f"  - {reason}: {count:,}")

    print("\nExports:")
    for path in export_paths:
        print(f"  - {path.relative_to(root)}")

    print("\n" + "=" * 70)
    print("Run complete. Review exports above for next steps.")
    print("=" * 70 + "\n")