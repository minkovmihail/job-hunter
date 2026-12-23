"""Shared, site-agnostic building blocks for the job-hunter pipeline.

Submodules (import from the specific module, not from this package):

- common.http      HTTP fetch primitive: retries with jittered backoff,
                   per-domain throttling, error classification, charset
                   decoding (fetch_text / FetchError / DomainThrottle)
- common.json_io   atomic JSON write, JSON load, timestamps, hashing
- common.jobs      stable job identifier (job_key)
- common.keywords  skills-aware include-keyword gate (keyword_matches)
- common.dates     detail-fetch decision + posted_at estimation from
                   coarse card dates (needs_detail_fetch, estimate_posted_at)
- common.storage   deterministic job evaluation, SQLite storage, export
"""
