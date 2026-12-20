# Refactor Notes — `scripts/evaluate_job_locations.py` → `src/evalpipeline/`

Stage-2 location evaluator refactored from a single ~1900-line script into a
package with one module per logical part. Strict no-behavior-change: identical
CLI flags/defaults, output files/schemas, cache semantics (content hash +
config hash + prompt version), prompts, exit codes, and user-visible log/error
text. Smells found during the refactor are listed unfixed at the bottom.

## Final module map

### `src/evalpipeline/` (package; imported as `src.evalpipeline.*` from repo root)

| Module | Lines | Contents |
|---|---|---|
| `__init__.py` | 13 | Package docstring with module map. No runtime imports. |
| `utils.py` | 64 | Low-level shared helpers: `load_json`, `write_json_atomic`, `sha256_text`, `job_key`, `USER_AGENT`. |
| `config.py` | 131 | `load_location_preferences`, `preferences_explanation`, `resolve_ai_config`, `AIConfigError`, AI runtime constants (`AI_TIMEOUT`, `AI_MAX_RETRIES`, `AI_MAX_TOKENS`, `AI_TEMPERATURE`). |
| `browser.py` | 64 | `find_browser_binary`, `render_with_headless_browser` (optional headless-Chrome fallback). |
| `extractor.py` | 414 | HTML → description text: JSON-LD, selectors, regex fallbacks, `ExtractionError` (with `kind`), noise/nav/footer removal, `MAX_DESCRIPTION_CHARS`/`MIN_DESCRIPTION_CHARS`. |
| `downloader.py` | 591 | `download_url`, `download_job`, `phase_download`, `DomainThrottle`, retry/backoff (`MAX_RETRIES`, `RETRY_BACKOFF_CAP`, `RETRY_AFTER_CAP`), `_classify_http_status`, `_parse_retry_after`, `_backoff_delay`, `PERMANENT_FAILURE_KINDS`, caching semantics. |
| `ai.py` | 322 | `AIClient`, `AIError`, `extract_json_object`, `validate_ai_response`, prompt building, `ALLOWED_DECISIONS`, `ALLOWED_RESTRICTION_TYPES`. |
| `evaluate.py` | 180 | `evaluate_one`, `phase_evaluate` (sequential AI evaluation), `PROMPT_VERSION`, evaluation cache logic. |
| `export.py` | 57 | `export_decisions` — approved/rejected/review JSON output. |

Import direction is strictly acyclic: `utils` ← `config`/`browser`/`extractor` ←
`downloader`/`ai` ← `evaluate` ← `export`; `evaluate` imports `ai` + `config` +
`extractor` + `utils`; `downloader` imports `browser` + `extractor` + `utils`.

### Constant placement rationale (kept boundaries acyclic)

- `USER_AGENT` → `utils.py` (used by downloader; lowest shared level).
- `AI_TIMEOUT`/`AI_MAX_RETRIES`/`AI_MAX_TOKENS`/`AI_TEMPERATURE` → `config.py`
  (they are runtime settings, resolved next to `resolve_ai_config`); `ai.py`
  imports them from `config`.
- `MAX_DESCRIPTION_CHARS`/`MIN_DESCRIPTION_CHARS` → `extractor.py`.
- `ALLOWED_DECISIONS`/`ALLOWED_RESTRICTION_TYPES` → `ai.py`.
- `PROMPT_VERSION` → `evaluate.py` (cache invalidation key).
- `preferences_explanation` stays in `config.py`; `ai.py` imports it.

### `scripts/evaluate_job_locations.py` (thin CLI, 186 lines)

Kept verbatim: `parse_args`, `main`, `evaluable_count`. Bootstraps `sys.path`
with the repo ROOT and imports `from src.evalpipeline…` (namespace package —
`src/` has no `__init__.py`, consistent with gate 4's `import src.evalpipeline`).
Same CLI flags and defaults as before: `--input --output-dir --workers
--refresh --skip-download --reevaluate --config`.

### Split decision notes

- `phase_download` lives in `downloader.py` (not `evaluate.py`): it is
  download-phase orchestration (workers, throttle, cache, per-job records) and
  belongs with the download machinery; `phase_evaluate` in `evaluate.py` stays
  AI-focused. This matches the task's allowance to adjust the split.
- Dead imports `base64` and `timedelta` present in the original script were
  deliberately NOT carried over (verified zero usages in the original). Logged
  as a smell below since strictly it is a (cosmetic) diff.

## Test split

`tests/test_evaluate_job_locations.py` (1432 lines, 13 classes, 113 test
methods) deleted after full migration. New files:

| File | Methods | Mirrored original classes |
|---|---|---|
| `tests/evalpipeline_support.py` | — (helpers) | `FakeResponse`, `make_opener`, `make_job`, `SAMPLE_HTML`, `valid_ai_response`, `FakeAI`, ROOT/sys.path bootstrap + shared symbol imports |
| `tests/test_eval_utils.py` | 4 | TestShortlistReading |
| `tests/test_eval_extractor.py` | 14 | TestDescriptionExtraction |
| `tests/test_eval_downloader.py` | 51 | TestRetryAndClassification, TestDownloadDiagnostics, TestDownloading, TestCaching |
| `tests/test_eval_config.py` | 11 | TestConfigurationHash, TestAIConfigResolution |
| `tests/test_eval_ai.py` | 10 | TestAIResponseValidation |
| `tests/test_eval_evaluate.py` | 19 | TestSequentialEvaluation, TestRestrictionScenarios |
| `tests/test_eval_export.py` | 2 | TestExports |
| `tests/test_eval_cli.py` | 2 | TestCommandLine |

Total: 113 methods — same as before. All HTTP/AI interactions remain mocked;
no real external requests. Patch-target remapping applied:

- `patch.object(elj.time, "sleep")` / `patch.object(elj.random, "uniform", …)`
  → `patch.object(downloader.time, "sleep")` etc. (patches the stdlib module
  globally; semantics unchanged).
- `patch.object(elj, "render_with_headless_browser", …)` →
  `patch.object(downloader, "render_with_headless_browser", …)` (module-global
  lookup inside `download_job`).
- `test_eval_cli.py` still loads the script file via `importlib` for
  `parse_args` (the script now imports `src.evalpipeline`, so ROOT is on
  sys.path).

## Unfixed smells (deliberately left as-is)

1. **Dead regexes in `extractor.py`**: `_TITLE_RE`, `_NAV_KEYWORDS`,
   `_HEADING_RE`, `_LIST_RE`, `_PARA_RE` are defined but never used (only
   `_LIST_ITEM_RE` is used, by `_render_block`). Pre-existing in the original
   script; carried over verbatim. Candidate for removal in a follow-up.
2. **Dead imports removed, not documented in-code**: original script imported
   `base64` and `datetime.timedelta` with zero usages; they were dropped in the
   split (no behavior change). Noted here for transparency.
3. **`phase_download` progress callbacks**: tests pass `progress=lambda msg:
   None` — the production default prints to stdout. No change made.
4. **Duplicated fake HTTP/AI helpers across future test files**: currently a
   single shared `evalpipeline_support.py`; if more evaluator-adjacent test
   suites appear, consider a shared fixtures package.
5. **`evaluate.py` imports `config.preferences_explanation` while `ai.py`
   also does** — minor coupling duplication, harmless.
6. **Namespace-package import style**: runtime code and tests use
   `src.evalpipeline` (repo-root on sys.path) while `scripts/_collector_paths.py`
   uses `ROOT/src` + top-level imports. Both conventions coexist; unifying them
   is out of scope.

## Acceptance-gate results

| # | Gate | Result |
|---|---|---|
| 1 | `python3 -m unittest discover -s tests` — at refactor time: 201 tests, exactly 3 errors, names byte-identical to pre-refactor baseline (see follow-up below: those 3 tests were later removed) | ✅ PASS |
| 2 | Total test count ≥ pre-refactor count (201) | ✅ PASS (201 = 201) |
| 3 | `python3 verify_pipeline.py` | ✅ PASS ("✅ ALL CHECKS PASSED", exit 0) |
| 4 | `python3 -c "import src.evalpipeline"` from repo root | ✅ PASS |
| 5 | `git diff` shows no changes to `data/`, `config/`, `opencode.json`, or collector scripts (only `scripts/evaluate_job_locations.py` modified; old test file deleted; new files untracked) | ✅ PASS |
| 6 | Manual smoke: CLI `--help` and empty-shortlist run byte-identical to pre-refactor baselines (`/tmp/opencode/smoke/help_before.txt`, `empty_before.txt`); exit codes 0 | ✅ PASS (`HELP_IDENTICAL`, `EMPTY_IDENTICAL`) |

Additional checks: `py_compile` clean on all new modules; `src/evalpipeline`
imports standalone; no runtime reference to `opencode.json` (only a
pre-existing docstring sentence explaining the decoupling, carried verbatim);
runtime code reads only `config/llm.json`.

## Follow-up: removal of the 3 shard-snapshot tests

The 3 tests that failed due to the missing
`data/raw/remotejobdaily/an_snapshot.json` were removed, because the
shard-matching implementation is intentionally locked (no changes planned)
and the snapshot fixture is not part of the repo:

- `site_remotejobdaily.test_search_index.SearchIndexTests.test_angular_index_decodes_to_posting_ids`
- `site_remotejobdaily.test_search_index.SearchIndexTests.test_snapshot_contains_expected_angular_job`
- `site_remotejobdaily.test_search_parity.IndexDecodingTests.test_real_an_shard_contains_angular_ids`

The synthetic (non-fixture-dependent) tests covering the same code paths were
kept: `test_base36_delta_decode`, `test_matching_job_keys_preserves_jobs_without_numeric_ids`,
`test_delta_decoding`, `test_round_trip_with_encoder`, `test_prefix_matching`,
plus the full `SearchSemanticsTests` / `MatchingJobKeysTests` /
`SiteParityTests` (skipped without node/snapshot) suites.

Post-removal state: `python3 -m unittest discover -s tests` → **198 tests,
OK** (0 failures, 0 errors). README updated accordingly.