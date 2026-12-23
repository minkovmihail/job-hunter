#!/usr/bin/env python3
"""Thin entry point for the generic collector runner.

The runner logic lives in ``jobhunter.runner``; this script only makes
``python3 scripts/update_jobs.py`` work as documented. Exit codes:
0 = success, 1 = failure, 2 = unknown collector, 130 = interrupted.
"""
from __future__ import annotations

import sys

from jobhunter.runner import main

if __name__ == "__main__":
    sys.exit(main())
