#!/usr/bin/env python3
"""Thin CLI entry point: second-stage AI evaluator.

The pipeline lives in the ``jobhunter.evalpipeline`` package; this script
keeps the original command-line interface. Never fetches job boards,
never re-runs filtering. Shortlisted jobs are read directly from the
SQLite history database (``data/jobs.sqlite3``). The repo root is
resolved from ``JOB_HUNTER_ROOT`` (see jobhunter.root).
"""
from __future__ import annotations

import sys

from jobhunter.evalpipeline.cli import main

if __name__ == "__main__":
    sys.exit(main())
