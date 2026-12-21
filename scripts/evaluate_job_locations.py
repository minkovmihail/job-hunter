#!/usr/bin/env python3
"""Thin CLI entry point: second-stage location evaluator.

The pipeline itself lives in the ``jobhunter.evalpipeline`` package
(config, downloader, extractor, browser, ai, evaluate, export). This
script keeps the original command-line interface unchanged.

The repo root (config/, data/) is resolved from the ``JOB_HUNTER_ROOT``
environment variable — see ``jobhunter.root``.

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

import sys

from jobhunter.evalpipeline.cli import main

if __name__ == "__main__":
    sys.exit(main())
