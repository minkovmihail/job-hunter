# AGENTS.md

## Asking questions

- You may ask me questions **at any time** whenever something is unclear or a decision is needed.
- **Ask instead of assuming.** If you are unsure about intent, preferences, or the right approach, ask — don't guess.
- If you find yourself in a reasoning loop (going back and forth between options without converging), stop and ask me rather than burning more turns on speculation.

## Environment setup (easy to miss)

- The `jobhunter` package must be installed once: `pip install --user --break-system-packages -e .`
- Repo root is resolved ONLY from the `JOB_HUNTER_ROOT` env var (deliberate user decision — do not infer it from package file locations; `tests/test_no_path_mutation.py` guards imports). Use the wrapper scripts (they export it) or `.envrc`/direnv:
  - `./run_update_jobs.sh [--collector NAME|--list]` — stage 1 collectors
  - `./run_evaluate_job_locations.sh` — stage 2 location evaluator
- **stdlib only** — no third-party runtime dependencies (no requests/bs4/pytest). Don't add deps.

## Commands

- Tests: `python3 -m unittest discover -s tests -v` (no real HTTP/AI; all mocked). Parity test `test_search_parity.py` needs `node` + a snapshot and self-skips without them.
- Sanity check that all expected files exist: `python3 verify_pipeline.py`.

## Architecture gotchas

- Stage 1 (`jobhunter/runner.py` + `jobhunter/collectors/<name>/`) discovers collectors automatically; add collectors as `jobhunter/collectors/<name>/collector.py` exposing `NAME` (== folder name) and `run() -> int`. **Never modify the runner to add a collector.** See the `.opencode/skills/add-collector` skill for the full contract.
- `jobhunter/remotejobdaily/search_index.py` is intentionally **locked**: it mirrors the site's search JS, verified by parity regression tests against `scripts/collectors/remotejobdaily/site_search_sim.js`. Don't "improve" matching behavior.
- `scripts/collectors/remotejobdaily/` are standalone scripts (parity oracle, snapshot tools) — NOT part of the installable package.
- Stage 2 (`jobhunter/evalpipeline/`, entry `scripts/evaluate_job_locations.py`) reads shortlisted jobs directly from the SQLite history database (`data/jobs.sqlite3`, rows whose latest filter evaluation passed; read-only) and never re-runs stage 1. Its LLM settings come ONLY from `config/llm.json`; `opencode.json` is agent config and is never consulted at runtime.
- All exports are atomic writes; the pipeline never deletes existing outputs on failure. `data/` (raw, processed, sqlite3) is gitignored.

## Where to look

- `README.md` is a brief overview (quick start, pipeline diagram, config pointers) — the detailed docs live in `docs/` (`docs/pipeline.md` for stage 1, `docs/ai-evaluation.md` for stage 2, `docs/development.md` for the project tree and conventions).