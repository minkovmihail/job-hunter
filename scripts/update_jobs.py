#!/usr/bin/env python3
"""
Generic collector runner for the job-hunter pipeline.

Collectors live in scripts/collectors/<name>/ and must provide a
collector.py exposing NAME (str) and run() -> int (see
scripts/collectors/__init__.py for the contract).

Usage:
  python3 scripts/update_jobs.py                      # run all collectors
  python3 scripts/update_jobs.py --collector remotejobdaily
  python3 scripts/update_jobs.py --list               # list collectors

Exit codes:
  0  all selected collectors succeeded
  1  at least one collector failed (or discovery/CLI error)
  2  unknown collector name
  130 interrupted by user
"""
from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from collectors import (
    COLLECTORS_DIR,
    CollectorError,
    discover_collectors,
    load_collector,
    run_collector,
)


def print_summary(results: list[tuple[str, int | None]]) -> None:
    """Print a per-collector success/failure summary."""
    print("\n" + "=" * 70)
    print("RUNNER SUMMARY")
    print("=" * 70)
    for name, code in results:
        if code == 0:
            status = "OK"
        elif code is None:
            status = "FAILED"
        else:
            status = f"FAILED (exit {code})"
        print(f"  {name}: {status}")
    print("=" * 70)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run job-data collectors from scripts/collectors/."
    )
    parser.add_argument(
        "--collector",
        action="append",
        metavar="NAME",
        help="Run only the named collector (repeatable). Defaults to all.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List available collectors and exit.",
    )
    args = parser.parse_args(argv)

    available = discover_collectors()

    if args.list:
        if not available:
            print(f"No collectors found in {COLLECTORS_DIR}")
        else:
            print("Available collectors:")
            for info in available:
                print(f"  - {info.name}")
        return 0

    if args.collector:
        selected = []
        for name in args.collector:
            if name not in {info.name for info in available}:
                print(
                    f"ERROR: Unknown collector '{name}'. "
                    f"Available: {', '.join(info.name for info in available) or '(none)'}",
                    file=sys.stderr,
                )
                return 2
            selected.append(name)
    else:
        if not available:
            print(f"ERROR: No collectors found in {COLLECTORS_DIR}", file=sys.stderr)
            return 1
        selected = [info.name for info in available]

    results: list[tuple[str, int | None]] = []
    exit_code = 0
    try:
        for name in selected:
            print("\n" + "#" * 70)
            print(f"# COLLECTOR: {name}")
            print("#" * 70)
            try:
                module = load_collector(name)
                code = run_collector(module)
            except KeyboardInterrupt:
                print("\nInterrupted by user.", file=sys.stderr)
                results.append((name, None))
                exit_code = 130
                break
            except CollectorError as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
                results.append((name, None))
                exit_code = 1
            except Exception as exc:
                print(f"FATAL ERROR: {exc}", file=sys.stderr)
                traceback.print_exc()
                results.append((name, None))
                exit_code = 1
            else:
                results.append((name, code))
                if code != 0:
                    exit_code = 1
    except KeyboardInterrupt:
        print("\nInterrupted by user.", file=sys.stderr)
        return 130

    print_summary(results)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
