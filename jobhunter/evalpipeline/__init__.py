"""Stage-2 AI evaluation pipeline (package split of
scripts/evaluate_job_locations.py).

Shared low-level helpers (HTTP fetching, JSON I/O, job keys, storage) live
in the site-agnostic ``jobhunter.common`` package.

Module map (import direction is strictly downward, no cycles):

- config     AI config resolution (config/llm.json) + location preferences
             + candidate profile (languages, profile_description)
- browser    optional headless-browser fallback for JS-rendered pages
- extractor  HTML -> description-text extraction (bs4/lxml optional)
- downloader HTTP fetching (via jobhunter.common.http), error kinds, phase_download
- ai         prompts (location/language/profile checks), AI client, response validation
- evaluate   sequential AI evaluation phase (phase_evaluate) + caching
- export     approved/rejected/review JSON export
- report     pretty HTML report (results.html) from the decision JSON files
"""