#!/usr/bin/env python3
"""Thin CLI entry point: second-stage AI evaluator.

The pipeline lives in the ``jobhunter.evalpipeline`` package; this script
keeps the original command-line interface. Never fetches RemoteJobDaily,
never re-runs filtering, never modifies shortlist.json. The repo root is
resolved from ``JOB_HUNTER_ROOT`` (see jobhunter.root).
"""
from __future__ import annotations

import sys

from jobhunter.evalpipeline.cli import main

if __name__ == "__main__":
    sys.exit(main())
