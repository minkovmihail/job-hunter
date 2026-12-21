#!/usr/bin/env python3
"""Thin entry point for the generic collector runner.

The runner logic lives in ``jobhunter.runner``; this script only makes
``python3 scripts/update_jobs.py`` work as documented. Collectors live in
``jobhunter/collectors/<name>/`` and must expose ``NAME`` (str) and
``run() -> int`` (see ``jobhunter/collectors/__init__.py`` for the
contract).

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

import sys

from jobhunter.runner import main

if __name__ == "__main__":
    sys.exit(main())
