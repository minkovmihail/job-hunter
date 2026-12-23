"""Shared, site-agnostic building blocks for the job-hunter pipeline.

Submodules (import from the specific module, not from this package):
common.http (fetch primitive), common.json_io (atomic JSON I/O),
common.jobs (job identity), common.keywords (keyword gate),
common.dates (posted-date estimation), common.storage (evaluation +
SQLite), common.pipeline (collector scaffolding).
"""
