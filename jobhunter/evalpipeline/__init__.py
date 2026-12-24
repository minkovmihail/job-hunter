"""Stage-2 AI evaluation pipeline (package split of
scripts/evaluate_job_locations.py).

Shared low-level helpers (HTTP fetching, JSON I/O, job keys, storage) live
in the site-agnostic ``jobhunter.common`` package. Module map (import
direction strictly downward, no cycles): config, browser, extractor,
downloader, ai, evaluate, export, report; cache provides the SQLite
description/evaluation caches.
"""