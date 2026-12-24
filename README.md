# Job Hunter — RemoteJobDaily Manual Update Pipeline

A manually-executed pipeline to collect, normalize, search, filter, and export jobs from RemoteJobDaily, then evaluate each matched job with an AI model for location restrictions, language requirements, and profile fit.

## Requirements

- Python 3.10+
- No third-party runtime dependencies (setuptools only for packaging)

## Installation

The `jobhunter` package must be installed (once) so imports work from any
working directory:

```bash
pip install --user --break-system-packages -e .
```

The repo root (config/, data/) is provided at runtime via the
`JOB_HUNTER_ROOT` environment variable — set it once in your shell profile:

```bash
export JOB_HUNTER_ROOT=/path/to/job-hunter
```

## Quick Start

```bash
# Option A: wrapper scripts (recommended) — they set JOB_HUNTER_ROOT for you
./run_update_jobs.sh                       # run all collectors
./run_update_jobs.sh --collector remotejobdaily
./run_evaluate_job_locations.sh            # stage 2

# Option B: scripts directly — export the repo root once per shell
export JOB_HUNTER_ROOT=/path/to/job-hunter
python3 scripts/update_jobs.py
python3 scripts/evaluate_job_locations.py

# Persist the env var so you don't have to export it every shell:
echo 'export JOB_HUNTER_ROOT=/path/to/job-hunter' >> ~/.bashrc
# Or use direnv: the repo ships a .envrc; run `direnv allow` once.

# List available collectors
python3 scripts/update_jobs.py --list

# Review your final job list
sqlite3 data/jobs.sqlite3 "SELECT source, title FROM jobs WHERE passed_filters=1 ORDER BY posted_at DESC"
```

## Pipeline Steps

`scripts/update_jobs.py` is a generic runner: it discovers collectors in
`jobhunter/collectors/<name>/` and runs each one (or a single named collector
via `--collector`). Each collector implements the module contract: a
`collector.py` exposing `NAME` (str) and `run() -> int`.

The remotejobdaily collector executes 8 steps in order:

1. **Fetch** — Download latest jobs from RemoteJobDaily
2. **Refresh shards** — Download search-index shards for keyword matching (re-downloaded on every run; the site's index grows as new jobs are posted, so a stale cache would silently drop matches for new jobs)
3. **Normalize** — Convert source data to consistent fields
4. **Keyword match** — Apply keyword matching using RemoteJobDaily's search index
5. **Filter** — Apply all deterministic filters from config
6. **Store** — Deduplicate and save to SQLite database
7. **Export** — Write JSON files atomically
8. **Summarize** — Print comprehensive run summary

## Configuration

Edit `config/filters.json` to customize your search:

```json
{
  "include_keywords": ["angular", "react"],
  "exclude_keywords": [],
  "locations": ["Remote job", "International", "Remote"],
  "regions": ["Europe", "Worldwide"],
  "categories": [],
  "contract_types": [],
  "seniority": [],
  "minimum_salary_value": null,
  "exclude_companies": [],
  "posted_within_days": 2
}
```

### Available Filters

- **include_keywords** (OR): Jobs must match at least one keyword
- **exclude_keywords**: Jobs matching these are rejected
- **locations**: Substring match against job location
- **regions**: Job must be in one of these regions (Worldwide always passes)
- **categories**: Job category must match one of these
- **contract_types**: Contract type must match one of these
- **seniority**: Seniority level must match one of these
- **minimum_salary_value**: Minimum salary value (numeric)
- **exclude_companies**: Substring match against company name
- **posted_within_days**: Job must be posted within N days

## Output Files

### Primary Output (Your Job List)
The SQLite database is the single source of truth for shortlisted jobs
(jobs whose latest filter evaluation passed):

```
data/jobs.sqlite3
```

### All Outputs
```
data/processed/all_jobs.json          — All normalized jobs
data/processed/keyword_matches.json   — Jobs matching include_keywords
data/processed/rejected_jobs.json     — Rejected jobs with reasons
data/raw/remotejobdaily/latest.json   — Raw dataset snapshot
data/jobs.sqlite3                     — Complete history database
```

## Search Behavior

Our implementation uses RemoteJobDaily's actual search-index algorithm:

- **Shard-based matching**: Uses base36 delta-encoded shards from the website
- **Prefix matching**: Matches words starting with query tokens
- **Text matching fallback**: Also checks title/company text directly

This means our implementation may find slightly more matches than the website's search (which uses only shards), but all website matches are included.

The shard-matching implementation is intentionally **locked**: it mirrors the
site's search JS exactly (verified by the parity regression tests against a
Node.js simulator of the site's algorithm). Changes to this behavior are not
planned.

### Known Differences from Website

The website uses only shard-index matching. Our implementation additionally checks title/company text, which can find a few extra matches (e.g., +12 React matches vs 287 on the website).

## Database

The SQLite database at `data/jobs.sqlite3` stores:

- All jobs ever fetched (never deleted)
- Deduplication by source ID with URL fallback
- `first_seen` timestamp (preserved across runs)
- `last_seen` timestamp (updated each run)
- Filter pass/fail status with rejection reasons

## Stage 2 — AI Evaluation (Location + Language + Profile Fit)

After stage 1 stores its filter results in the SQLite database, the second
stage reads the shortlisted jobs **directly from the database** (every job
whose latest filter evaluation passed, across all sources), downloads each
job's full description from the original job board, and asks the configured
AI model to evaluate it in three areas:

1. **Location restrictions** — residency, employment country, work
   authorization, remote-work region, timezone overlap — against your
   configured location preferences (`locations` / `regions` in
   `config/filters.json`).
2. **Language requirements** — the job's spoken/written language
   requirements vs the languages you speak (`languages` in `config/llm.json`).
   Any requirement for a language you don't speak is a rejection; English
   requirements always pass when English is in your languages.
3. **Profile fit** — the detailed description vs a free-text candidate
   profile you provide (`profile_description` in `config/llm.json`), e.g.
   *"I am a JavaScript frontend, backend or full-stack developer, interested
   in hands-on development and consulting positions. I am not interested in
   sales, devops, marketing or management roles."* An explicitly excluded
   role type (sales, DevOps, marketing, management…) is a rejection;
   ambiguous or subtle mismatches go to review.

The three sub-decisions are combined into one verdict per job: a job is
**rejected** when any check is incompatible, goes to **review** when any is
uncertain, and is **approved** only when all three are compatible.

Stage 1 is never modified: the database is opened read-only by stage 2.
No new filtering, fetching of job boards, or re-running of stage-1 logic
happens here.

```bash
# Full run: download descriptions (8 concurrent workers) + AI evaluation
python3 scripts/evaluate_job_locations.py

# Reuse cached descriptions, re-run only the AI evaluation
python3 scripts/evaluate_job_locations.py --skip-download --reevaluate

# Force fresh downloads and fresh evaluations
python3 scripts/evaluate_job_locations.py --refresh --reevaluate

# Custom database / output directory
python3 scripts/evaluate_job_locations.py \
  --db data/jobs.sqlite3 \
  --output-dir data/processed \
  --workers 4
```

### Options

| Flag | Effect |
|------|--------|
| `--db` | SQLite database to read shortlisted jobs from (default `data/jobs.sqlite3`) |
| `--output-dir` | Where all outputs are written (default `data/processed`) |
| `--workers` | Download thread count (default 8) |
| `--refresh` | Re-download all descriptions even if cached |
| `--skip-download` | Skip downloading; evaluate saved descriptions |
| `--reevaluate` | Ignore cached AI evaluations and re-run them |
| `--config` | Filters config to read location preferences from |
| `--llm-config` | LLM config to read model settings, languages and profile from |
| `--no-html` | Skip generating the `results.html` report |

### How It Works

**Phase 1 — concurrent download.** Shortlisted jobs are read from the
database (read-only; newest-posted first) and their descriptions are
downloaded with a `ThreadPoolExecutor` (default 8 workers). A per-domain throttle (max 2
concurrent requests, 0.5 s minimum interval) keeps requests polite, and
requests carry browser-style headers. The download is robust: temporary
errors (HTTP 429, 5xx, timeouts, network errors) are retried up to 3 times
with exponential backoff, honoring `Retry-After` when the server sends it.
Permanent failures (401/403/404/410) are reported and **never** retried or
bypassed. Each job record carries a machine-readable `error_kind`
(`http_403`, `http_429`, `timeout`, `network`, `cookie_wall`,
`javascript_required`, `missing_description`, `source_api_*`, …) plus the
HTTP status and retry count, so failures are diagnosable from
`description_download_report.json`.

Before any HTML fetch, a **source provider** is consulted for sources that
publish an official public agent API instead of downloadable HTML.
jobgether.com's pages sit behind Cloudflare (plain fetches get 403), so its
descriptions are fetched from the official public MCP server
(`/astroapi/ai/mcp`, `getJob` tool, no auth) — plain text/Markdown, never
HTML. Provider successes are cached like any other description; provider
failures fall through to the normal HTML download path and are recorded
with a `source_api_*` error kind (never treated as permanent failures).

Extraction is attempted in order of reliability:

1. **JSON-LD `JobPosting`** structured data (including `@graph` lists)
2. **Platform/microdata selectors** for known job boards (e.g. Greenhouse,
   Lever, Ashby, Indeed `#jobDescriptionText`, schema.org microdata)
3. **Well-known description containers** (`job-description`,
   `posting-content`, …)
4. **Generic body render** with navigation/footer/cookie/consent chrome
   removed (requires `beautifulsoup4` + `lxml`; falls back to a regex-only
   pass if not installed)
5. **Meta description** as a last resort

Pages that yield only cookie notices, navigation, or error screens are
rejected, never treated as valid descriptions. When a page genuinely
requires JavaScript (an app shell with a `<noscript>` notice or JS-only
roots), the script optionally renders it once with an existing local
Chromium/Chrome installation (`--headless=new --dump-dom`) before giving
up. This is gated by the `JOB_HUNTER_BROWSER_RENDER` environment variable
(`0` disables it) and only ever used for `javascript_required` pages —
never to bypass access restrictions. If rendering is unavailable, the job
is classified for manual review instead.

**Phase 2 — sequential AI evaluation.** Each description is sent, one at a
time and in order, to the model configured in `config/llm.json` (an
OpenAI-compatible `/chat/completions` endpoint). The model receives the job
title, company, location metadata, your configured location preferences, the
languages you speak, your candidate profile description, and the full
description, and must return structured JSON with three sub-verdicts
(`location`, `language`, `profile_fit`), each with decision
(`compatible` / `incompatible` / `uncertain`), reasoning, and exact quotes
as evidence. The top-level decision is computed deterministically from the
sub-decisions (incompatible > uncertain > compatible), so a model that
contradicts its own sub-verdicts cannot slip a rejection or approval past
the combination rule. Every quote is verified against the description text;
unverifiable quotes are discarded. A restriction flag contradicted by a
`compatible` location sub-verdict is downgraded to `uncertain`. When in
doubt the model must prefer `uncertain` over rejecting.

The AI endpoint, model, and runtime settings are read **only** from
`config/llm.json` (see [LLM configuration](#llm-configuration)); nothing is
hardcoded or invented, and `opencode.json` is never consulted at runtime. AI
failures are recorded as errors (never treated as compatible) and are retried
on the next run.

### LLM Configuration

Runtime LLM settings live in `config/llm.json` and are fully decoupled from
development/agent settings in `opencode.json`:

```json
{
  "provider": "janas",
  "model": "qwen4-35b-a3b-gq4km",
  "base_url": "http://127.0.0.1:8080/v1",
  "api_key_env": null,
  "max_tokens": 2048,
  "temperature": 0.0,
  "timeout_seconds": 300,
  "max_retries": 1,
  "languages": ["English"],
  "profile_description": "I am a JavaScript frontend, backend or full-stack developer..."
}
```

| Field | Required | Meaning |
|-------|----------|---------|
| `provider` | yes | Provider name (informational; included in the model reference) |
| `model` | yes | Model ID sent to the endpoint |
| `base_url` | yes | OpenAI-compatible endpoint (appends `/chat/completions`) |
| `api_key_env` | no | Name of the environment variable holding the API key (never the key itself); `null` for endpoints without auth |
| `max_tokens` | no | Max tokens per response (default 2048) |
| `temperature` | no | Sampling temperature (default 0.0) |
| `timeout_seconds` | no | Per-request timeout (default 300) |
| `max_retries` | no | Controlled retries on malformed/failed response (default 1) |
| `languages` | no | Languages the candidate speaks; jobs requiring any other language are rejected (default `["English"]`) |
| `profile_description` | no | Free-text candidate profile the AI compares job descriptions against (default `""` = profile check always uncertain) |

The file must exist and be valid; if it is missing or incomplete the script
fails fast with a clear message instead of falling back to anything.

### Caching

- **Descriptions** are cached by content hash + stable job id (`source_id`,
  falling back to URL). A cached description is reused when the URL is
  unchanged; `--refresh` forces re-download; `--skip-download` skips the
  download phase entirely. A failed re-download never destroys a previously
  successful description.
- **Failed downloads** are remembered too: permanent failures (403/404/…)
  are skipped on later runs instead of re-fetching the same dead link,
  while temporary failures (429/5xx/timeouts/network) are retried
  automatically on the next run. `--refresh` retries everything.
- **Evaluations** are cached by job id + description content hash + config
  hash (of your location preferences) + profile hash (of your languages +
  profile description) + prompt version. Changing `config/filters.json`
  locations/regions, `config/llm.json` languages/profile_description,
  updating a description, or bumping the prompt version automatically
  triggers re-evaluation. `--reevaluate` forces it unconditionally.

### Stage 2 Output Files

```
data/processed/job_descriptions.json          — Descriptions + metadata (all jobs)
data/processed/description_download_report.json — Per-job download status/errors
data/processed/location_evaluations.json      — Full AI evaluation state (cache source)
data/processed/location_approved.json         — decision: compatible on all checks ⭐
data/processed/location_rejected.json         — decision: incompatible on any check
data/processed/location_review.json           — uncertain / AI errors / missing descriptions
data/processed/results.html                   — Pretty HTML report (all three sections) ⭐
```

All exports preserve every original job field, attach the description text,
and are written atomically. Each evaluated record carries the full
`location_evaluation` object (per-check sub-verdicts for `location`,
`language` and `profile_fit`, plus the combined `decision`), and rejected
jobs a `decision_reason` string naming the failing check(s). Jobs with no
downloadable description or AI errors always land in `location_review.json`
for manual review.

### HTML Report (`results.html`)

Every stage-2 run also renders a self-contained HTML report (no external
assets) from the three decision JSON files, with three sections — Approved,
Review, Rejected — each a table with one row per job:

| Title | Posted At | Company | Source | Category | Reason |
|-------|-----------|---------|--------|----------|--------|

- The **Reason** column shows why a job landed in its section:
  `decision_reason` (which check failed and why, for rejections), or
  `review_reason` (`uncertain`, an AI error, or a missing description).
- The title is a hyperlink to the job's `url` field (opens in a new tab).
- Rows in every section are sorted by `posted_at`, newest on top; jobs with
  a missing/unparseable timestamp sink to the bottom.
- The page has a dark/light-aware style and summary badges (counts per
  section). Skipped with `--no-html`.


### What the AI Checks (and Does Not Check)

The model evaluates three areas:

**Location restrictions** (where you can live and work):

- Residency requirements ("must reside in Germany")
- Employment-country limits ("we can only employ candidates in the US")
- Work authorization requirements (citizenship, clearance, visa sponsorship)
- Remote-work region limits ("remote within Europe only")
- Timezone overlap requirements

It explicitly does **not** treat company headquarters, office, or team
location mentions as restrictions (e.g. "HQ in New York, fully remote" is
compatible).

**Language requirements**: a job requiring a language you don't speak
(e.g. "Fluent German required" when `languages: ["English"]`) is
incompatible; English requirements always pass. Ambiguous language
expectations go to review.

**Profile fit**: the detailed description vs your `profile_description`.
Explicitly excluded role types (sales, DevOps, marketing, management…) are
incompatible; a clearly matching role (JavaScript full-stack development,
consulting) is compatible; subjective or subtle mismatches go to review.

It does **not** evaluate skills, salary, seniority, or CV suitability —
those remain stage-1/filter concerns.

### Known Extraction Limitations

- Some job boards block automated requests (HTTP 403) or serve content only
  via JavaScript; those jobs appear as download failures and go to review.
  Sources with an official public agent API (currently jobgether.com, via
  its MCP `getJob` tool) are instead served from that API, so their
  descriptions download successfully.
- HTML structure varies per board, so extraction falls back to a generic
  render when no structured description container exists; very sparse pages
  are rejected rather than misreported.
- The AI's judgment is a filter, not a guarantee: ambiguous listings are
  routed to `location_review.json` for human review by design.

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

All tests should pass (no test makes real external HTTP or AI requests —
all network and model interactions are mocked).


## Project Structure

```
job-hunter/
├── pyproject.toml              # Packaging metadata (setuptools; stdlib-only deps)
├── .envrc                      # direnv: exports JOB_HUNTER_ROOT automatically
├── run_update_jobs.sh          # Wrapper: sets JOB_HUNTER_ROOT, runs scripts/update_jobs.py
├── run_evaluate_job_locations.sh # Wrapper: sets JOB_HUNTER_ROOT, runs scripts/evaluate_job_locations.py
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
│   │   │   ├── collector.py    # JSGuruJobs collector (fetch, parse, filter, export)
│   │   │   ├── fetcher.py      # Site URL builders + listing parsing
│   │   │   ├── parser.py       # Listing/detail parsing
│   │   │   └── filters.py      # Keyword filtering on top of shared evaluate()
│   │   ├── devbg/
│   │   │   ├── collector.py    # dev.bg collector (fetch, parse, filter, export)
│   │   │   ├── fetcher.py      # Site URL builders + results-counter parsing
│   │   │   ├── parser.py       # Listing/detail parsing + year-less date inference
│   │   │   └── filters.py      # Keyword filtering on top of shared evaluate()
│   │   └── jobgether/
│   │       ├── collector.py    # Jobgether collector (JSON API, fetch, filter, export)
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
│   │   ├── pipeline.py         # Collector scaffolding: run wrapper, config, export, summary
│   │   └── storage.py          # Deterministic evaluation, SQLite, export
│   ├── remotejobdaily/         # RemoteJobDaily library (source, search index)
│   │   ├── source.py               # Fetch and normalize
│   │   ├── search_index.py         # Search-index implementation
│   └── evalpipeline/               # Stage 2: AI evaluator package
│       ├── __init__.py             # Package docstring + module map
│       ├── cli.py                  # Stage-2 CLI (parse_args, main)
│       ├── config.py               # Location preferences + AI config + candidate profile (config/llm.json)
│       ├── browser.py              # Optional headless-browser rendering fallback
│       ├── extractor.py            # HTML → description text (JSON-LD, selectors, regex)
│       ├── downloader.py           # Downloads via common.http, record schema, caching
│       ├── source_providers.py     # Source-specific description providers (jobgether MCP getJob)
│       ├── ai.py                   # AIClient, prompts (location/language/profile), response validation
│       ├── evaluate.py             # Sequential AI evaluation + evaluation cache
│       ├── export.py               # approved/rejected/review JSON export
│       └── report.py               # pretty HTML report (results.html)
├── config/
│   ├── filters.json            # Filter configuration (+ location preferences for stage 2)
│   └── llm.json                # Runtime LLM settings + stage-2 check knobs (languages, profile_description)
├── tests/
│   ├── test_runners.py         # Collector runner / contract tests
│   ├── test_no_path_mutation.py # Regression guard: imports never touch sys.path
│   ├── evalpipeline_support.py # Shared helpers for stage 2 tests (mocked HTTP + AI)
│   ├── test_eval_utils.py      # Stage 2: common (JSON I/O, job keys) tests
│   ├── test_eval_config.py     # Stage 2: config/hash tests
│   ├── test_eval_extractor.py  # Stage 2: description extraction tests
│   ├── test_eval_downloader.py # Stage 2: download/retry/cache tests
│   ├── test_eval_source_providers.py # Stage 2: source-provider (jobgether MCP) tests
│   ├── test_eval_ai.py         # Stage 2: AI response validation tests
│   ├── test_eval_evaluate.py   # Stage 2: sequential evaluation + scenarios
│   ├── test_eval_export.py     # Stage 2: export tests
│   ├── test_eval_report.py     # Stage 2: HTML report tests
│   ├── test_eval_cli.py        # Stage 2: CLI argument tests
│   ├── jsgurujobs/             # JSGuruJobs collector tests
│   │   └── test_jsgurujobs.py  # Parser/filters/pagination/end-to-end tests
│   ├── devbg/                  # dev.bg collector tests
│   │   └── test_devbg.py       # Parser/filters/pagination/end-to-end tests
│   ├── jobgether/              # Jobgether collector tests
│   │   └── test_jobgether.py   # Parser/filters/pagination/end-to-end tests
│   ├── remotejobdaily/         # RemoteJobDaily collector tests
│       ├── test_update_pipeline.py # Pipeline tests
│       ├── test_pipeline.py        # Core pipeline tests
│       ├── test_search_index.py    # Search-index tests
│       └── test_search_parity.py   # Site search-parity regression tests
├── data/
│   ├── raw/remotejobdaily/     # Raw snapshots and shards
│   ├── processed/              # Exported JSON files
│   └── jobs.sqlite3            # History database
└── README.md                   # This file
```

### Adding a New Collector

Create `jobhunter/collectors/<name>/collector.py` exposing:

- `NAME`: a string equal to the folder name
- `run() -> int`: the collection pipeline, returning an exit code

The runner picks it up automatically (`python3 scripts/update_jobs.py --list`).

## Scope

This implementation:

✅ Fetches and stores jobs manually (no scheduler)  
✅ Preserves RemoteJobDaily's search-index format  
✅ Applies all configured filters deterministically  
✅ Exports JSON with atomic writes  
✅ Tracks job history with deduplication  
✅ Downloads job descriptions concurrently and evaluates location restrictions, language requirements, and profile fit with the configured AI model (stage 2, refactored into the `jobhunter.evalpipeline` package)

## License

Personal research project.
