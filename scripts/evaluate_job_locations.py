#!/usr/bin/env python3
"""Thin CLI entry point: second-stage AI evaluator.

The pipeline itself lives in the ``jobhunter.evalpipeline`` package
(config, downloader, extractor, browser, ai, evaluate, export). This
script keeps the original command-line interface unchanged.

The repo root (config/, data/) is resolved from the ``JOB_HUNTER_ROOT``
environment variable — see ``jobhunter.root``.

Reads the existing shortlist, downloads the detailed job descriptions
concurrently (ThreadPoolExecutor), saves them, and then evaluates each
description sequentially with the AI model configured in config/llm.json.

The AI evaluates three areas of each description:
  - location restrictions vs the configured location preferences
    (config/filters.json),
  - language requirements vs the languages the candidate speaks
    (``languages`` in config/llm.json),
  - role/responsibility fit vs the free-text candidate profile
    (``profile_description`` in config/llm.json).
No CV comparison, no suitability scoring beyond these checks.

Phases:
  1. PHASE 1 — download descriptions concurrently, save to disk.
  2. PHASE 2 — AI evaluation, strictly sequential, one job at a time.

Never fetches RemoteJobDaily, never re-runs filtering, never modifies
shortlist.json.
"""
from __future__ import annotations

import sys

from jobhunter.evalpipeline.cli import main

if __name__ == "__main__":
    sys.exit(main())
