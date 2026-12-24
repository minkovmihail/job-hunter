# Development

## Project structure

```
job-hunter/
├── pyproject.toml              # Packaging metadata (setuptools; stdlib-only deps)
├── .envrc                      # direnv: exports JOB_HUNTER_ROOT automatically
├── run_update_jobs.sh          # Wrapper: sets JOB_HUNTER_ROOT, runs scripts/update_jobs.py
├── run_evaluate_job_locations.sh # Wrapper: sets JOB_HUNTER_ROOT, runs scripts/evaluate_job_locations.py
├── verify_pipeline.py          # Sanity check: all expected files exist
├── docs/                       # Detailed documentation
│   ├── pipeline.md             # Stage 1: collectors, filters, search index, database
│   ├── ai-evaluation.md        # Stage 2: AI evaluation, LLM config, caching, report
│   └── development.md          # This file
├── scripts/
│   ├── update_jobs.py          # Thin entry point for the collector runner
│   ├── evaluate_job_locations.py # Thin entry point for stage 2
│   └── collectors/             # Standalone per-site scripts (not part of the package)
│       └── remotejobdaily/
│           ├── collect_remotejobdaily.py # Collect and normalize jobs
│           ├── fetch_index_shards.py     # Download search-index shards
│           ├── filter_and_store.py       # Apply filters and store in SQLite
│           ├── search_snapshot.py        # Test indexed search against a snapshot
│           ├── validate_search.py        # Search parity validation vs site JS
│           └── site_search_sim.js        # Node.js parity oracle for the site's search JS
├── jobhunter/                  # The installable package (import as jobhunter.*)
│   ├── root.py                 # Repo-root resolution (JOB_HUNTER_ROOT env var)
│   ├── runner.py               # Generic collector runner (main(argv) -> int)
│   ├── collectors/             # Collector contract + discovery/loading
│   │   ├── __init__.py         # discover/load/validate/run utilities
│   │   ├── remotejobdaily/
│   │   │   └── collector.py    # Collector contract entry point (run() -> int)
│   │   ├── jsgurujobs/
│   │   │   ├── collector.py    # JSGuruJobs collector (fetch, parse, filter, store)
│   │   │   ├── fetcher.py      # Site URL builders + listing parsing
│   │   │   ├── parser.py       # Listing/detail parsing
│   │   │   └── filters.py      # Keyword filtering on top of shared evaluate()
│   │   ├── devbg/
│   │   │   ├── collector.py    # dev.bg collector (fetch, parse, filter, store)
│   │   │   ├── fetcher.py      # Site URL builders + results-counter parsing
│   │   │   ├── parser.py       # Listing/detail parsing + year-less date inference
│   │   │   └── filters.py      # Keyword filtering on top of shared evaluate()
│   │   └── jobgether/
│   │       ├── collector.py    # Jobgether collector (JSON API, fetch, filter, store)
│   │       ├── fetcher.py      # API URL builders + response-envelope parsing
│   │       ├── parser.py       # Offer parsing + geo-string → regions mapping
│   │       └── filters.py      # Keyword filtering on top of shared evaluate()
│   ├── common/                 # Shared, site-agnostic building blocks
│   │   ├── __init__.py         # Package docstring (no re-exports)
│   │   ├── http.py             # Fetch primitive: retries, throttle, decoding
│   │   ├── json_io.py          # Atomic JSON write, load, timestamps, hashing
│   │   ├── jobs.py             # Stable job identifier (job_key)
│   │   ├── keywords.py         # Skills-aware include-keyword gate
│   │   ├── dates.py            # Detail-fetch decision + posted_at estimation
│   │   ├── pipeline.py         # Collector scaffolding: run wrapper, config, filter pass, summary
│   │   └── storage.py          # Deterministic evaluation, SQLite ingest, shortlist query
│   ├── remotejobdaily/         # RemoteJobDaily library (source, search index)
│   │   ├── source.py               # Fetch and normalize
│   │   ├── search_index.py         # Search-index implementation (locked; parity-tested)
│   ├── evalpipeline/           # Stage 2: AI evaluator package
│   │   ├── __init__.py             # Package docstring + module map
│   │   ├── cli.py                  # Stage-2 CLI (parse_args, main)
│   │   ├── config.py               # Location preferences + AI config + candidate profile (config/llm.json)
│   │   ├── browser.py              # Optional headless-browser rendering fallback
│   │   ├── completeness.py         # Suspicious-extraction guard + generic ATS-embed URL detection
│   │   ├── recovery.py             # Generic ATS-embed recovery (two-hop URL discovery)
│   │   ├── extractor.py            # HTML → description text (JSON-LD, selectors, regex)
│   │   ├── downloader.py           # Downloads via common.http, record schema, caching
│   │   ├── source_providers.py     # Source-specific description providers (jobgether MCP getJob)
│   │   ├── ai.py                   # AIClient, prompts (location/language/profile), response validation
│   │   ├── cache.py                # SQLite stage-2 caches (descriptions + evaluations)
│   │   ├── evaluate.py             # Sequential AI evaluation + evaluation cache
│   │   ├── export.py               # approved/rejected/review classification
│   │   └── report.py               # pretty HTML report (results.html at repo root)
├── config/
│   ├── filters.json            # Filter configuration (+ location preferences for stage 2)
│   └── llm.json                # Runtime LLM settings + stage-2 check knobs (languages, profile_description)
├── tests/
│   ├── test_runners.py         # Collector runner / contract tests
│   ├── test_entry_points.py    # Entry-point (scripts) tests
│   ├── test_no_path_mutation.py # Regression guard: imports never touch sys.path
│   ├── test_common_http.py     # Shared HTTP fetch primitive tests
│   ├── test_common_json_io.py  # Shared JSON I/O tests
│   ├── test_common_storage.py  # Shared storage/filter tests
│   ├── evalpipeline_support.py # Shared helpers for stage 2 tests (mocked HTTP + AI)
│   ├── test_eval_utils.py      # Stage 2: common (JSON I/O, job keys) tests
│   ├── test_eval_config.py     # Stage 2: config/hash tests
│   ├── test_eval_extractor.py  # Stage 2: description extraction tests
│   ├── test_eval_downloader.py # Stage 2: download/retry/cache tests
│   ├── test_eval_completeness.py # Stage 2: completeness guard + ATS-embed recovery tests
│   ├── test_eval_source_providers.py # Stage 2: source-provider (jobgether MCP) tests
│   ├── test_eval_ai.py         # Stage 2: AI response validation tests
│   ├── test_eval_evaluate.py   # Stage 2: sequential evaluation + scenarios
│   ├── test_eval_cache.py      # Stage 2: SQLite cache tests
│   ├── test_eval_export.py     # Stage 2: classification tests
│   ├── test_eval_report.py     # Stage 2: HTML report tests
│   ├── test_eval_cli.py        # Stage 2: CLI argument tests
│   ├── jsgurujobs/             # JSGuruJobs collector tests
│   │   └── test_jsgurujobs.py  # Parser/filters/pagination/end-to-end tests
│   ├── devbg/                  # dev.bg collector tests
│   │   └── test_devbg.py       # Parser/filters/pagination/end-to-end tests
│   ├── jobgether/              # Jobgether collector tests
│   │   └── test_jobgether.py   # Parser/filters/pagination/end-to-end tests
│   ├── remotejobdaily/         # RemoteJobDaily collector tests
│   │   ├── test_update_pipeline.py # Pipeline tests
│   │   ├── test_pipeline.py        # Core pipeline tests
│   │   ├── test_search_index.py    # Search-index tests
│   │   ├── test_shard_refresh.py   # Shard refresh tests
│   │   └── test_search_parity.py   # Site search-parity regression tests
├── data/                   # (gitignored) raw/ + jobs.sqlite3
├── results.html                # Stage-2 report output (gitignored)
└── README.md                   # This file (kept brief; details live in docs/)
```

## Adding a new collector

Create `jobhunter/collectors/<name>/collector.py` exposing:

- `NAME`: a string equal to the folder name
- `run() -> int`: the collection pipeline, returning an exit code

The runner picks it up automatically (`python3 scripts/update_jobs.py --list`).
**Never modify the runner to add a collector.** See the
`.opencode/skills/add-collector` skill for the full contract (module
contract, parsing strategy, shared helpers, filters, crawl strategy, tests,
live smoke-test protocol).

## Repo root resolution

The repo root (config/, data/) is resolved ONLY from the `JOB_HUNTER_ROOT`
environment variable — never inferred from the package's file location
(`tests/test_no_path_mutation.py` guards imports). The wrapper scripts
(`run_update_jobs.sh`, `run_evaluate_job_locations.sh`) export it; `.envrc`
sets it via direnv; entry points fail fast with a clear error when it is
unset.

## Running tests

```bash
python3 -m unittest discover -s tests -v
```

All tests pass without real external HTTP or AI requests — all network and
model interactions are mocked. The parity test `test_search_parity.py` needs
`node` + a snapshot and self-skips without them.

Sanity check that all expected files exist:

```bash
python3 verify_pipeline.py
```

## Conventions

- **stdlib only** — no third-party runtime dependencies (no
  requests/bs4/pytest). Don't add deps. `beautifulsoup4`/`lxml` are optional
  runtime accelerators for stage-2 extraction only.
- **Atomic writes everywhere** — `results.html` is written via temp file +
  rename; SQLite writes are committed transactions; the pipeline never
  deletes existing outputs on failure.
- `data/` (raw, sqlite3) and the root `results.html` are gitignored.
- `jobhunter/remotejobdaily/search_index.py` is intentionally **locked**: it
  mirrors the site's search JS, verified by parity regression tests against
  `scripts/collectors/remotejobdaily/site_search_sim.js`. Don't "improve"
  matching behavior.