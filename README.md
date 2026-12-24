# Job Hunter — Manual Job Collection + AI Evaluation Pipeline

A manually-executed pipeline to collect, normalize, search, filter, and export
jobs from several job boards (RemoteJobDaily, JSGuruJobs, dev.bg, jobgether),
then evaluate each shortlisted job with an AI model for location restrictions,
language requirements, and profile fit.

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

## Pipeline overview

**Stage 1 — collect & filter.** The runner discovers collectors in
`jobhunter/collectors/<name>/` and runs each one (or a single named collector
via `--collector`). Each collector fetches a job board, normalizes jobs,
applies the deterministic filters from `config/filters.json`, and stores
results in the SQLite history database (`data/jobs.sqlite3`) — the database
is the only stage-1 output. See [docs/pipeline.md](docs/pipeline.md).

**Stage 2 — AI evaluation.** Reads the shortlisted jobs directly from the
database, downloads each job's full description (with retries,
per-domain throttling, ATS-embed recovery, and source-API providers), then
asks the AI model configured in `config/llm.json` to evaluate three checks —
location restrictions, language requirements, and profile fit — and writes a
single pretty HTML report (`results.html` at the repo root). Its description
and evaluation caches live in extra tables of the same database; the `jobs`
table is never modified. Stage 1 is never re-run. See
[docs/ai-evaluation.md](docs/ai-evaluation.md).

```
┌─────────────┐   ┌──────────────────────┐   ┌─────────────────────┐
│ job boards  │ → │ stage 1: collectors  │ → │ data/jobs.sqlite3   │
│             │   │ (filter + store)     │   │ (shortlisted jobs)  │
└─────────────┘   └──────────────────────┘   └──────────┬──────────┘
                                                        │ read + cache tables
                                                        ▼
                                             ┌─────────────────────┐
                                             │ stage 2: AI         │
                                             │ evaluation →        │
                                             │ results.html        │
                                             └─────────────────────┘
```

## Configuration

Two config files drive the pipeline:

- **`config/filters.json`** — stage-1 filters (include/exclude keywords,
  locations, regions, categories, contract types, seniority, minimum salary,
  excluded companies, posting age) plus the location preferences stage 2
  evaluates against. See [docs/pipeline.md](docs/pipeline.md#filters).
- **`config/llm.json`** — the AI endpoint, model, runtime settings, and the
  stage-2 check knobs (`languages`, `profile_description`). It is the only
  runtime LLM source; `opencode.json` is never consulted at runtime. See
  [docs/ai-evaluation.md](docs/ai-evaluation.md#llm-configuration).

## Output files

Primary output (your job list) — the SQLite database is the single source of
truth for shortlisted jobs (jobs whose latest filter evaluation passed):

```
data/jobs.sqlite3
```

Stage 2 has exactly one output file: `results.html` at the repo root (⭐),
with the Approved / Review / Rejected sections. The stage-2 description and
evaluation caches are stored in extra tables of `data/jobs.sqlite3`. Full
details and the per-stage output lists are in the docs.

## Documentation

| Document | Contents |
|----------|----------|
| [docs/pipeline.md](docs/pipeline.md) | Stage 1: collector contract, built-in collectors, shared building blocks, filters, RemoteJobDaily search behavior, database, outputs |
| [docs/ai-evaluation.md](docs/ai-evaluation.md) | Stage 2: flags, download pipeline (providers, extraction, ATS-embed recovery, headless fallback), AI checks + safety rails, LLM config, caching, outputs, HTML report |
| [docs/development.md](docs/development.md) | Full project tree, adding a new collector, repo-root resolution, tests, conventions |

## Running tests

```bash
python3 -m unittest discover -s tests -v
```

All tests should pass (no test makes real external HTTP or AI requests —
all network and model interactions are mocked). Sanity check that all
expected files exist: `python3 verify_pipeline.py`.

## Scope

This implementation:

✅ Fetches and stores jobs manually (no scheduler)
✅ Preserves RemoteJobDaily's search-index format
✅ Applies all configured filters deterministically
✅ Stores all results in SQLite (atomic writes)
✅ Tracks job history with deduplication
✅ Downloads job descriptions concurrently and evaluates location restrictions, language requirements, and profile fit with the configured AI model (stage 2, in the `jobhunter.evalpipeline` package)

## License

Personal research project.