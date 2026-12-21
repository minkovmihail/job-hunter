"""Stage-2 location-evaluation pipeline (package split of
scripts/evaluate_job_locations.py).

Module map (import direction is strictly downward, no cycles):

- utils      shared low-level helpers (JSON I/O, hashing, timestamps, job_key)
- config     AI config resolution (config/llm.json) + location preferences
- browser    optional headless-browser fallback for JS-rendered pages
- extractor  HTML -> description-text extraction (bs4/lxml optional)
- downloader HTTP fetching, retries/throttling, error kinds, phase_download
- ai         prompts, AI client, response validation
- evaluate   sequential AI evaluation phase (phase_evaluate) + caching
- export     approved/rejected/review JSON export
"""