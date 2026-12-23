---
name: Add Collector
description: How to build a new job-board collector for the job-hunter pipeline (jobhunter/collectors/<name>/) — module contract, parsing strategy, shared helpers, filters, crawl strategy, tests, and live smoke-test protocol.
---

# Adding a new collector to job-hunter

A collector is a self-contained package under `jobhunter/collectors/<name>/` that
crawls one job board, normalizes jobs into the shared schema, applies filters,
stores to SQLite, and exports JSON. Collectors are auto-discovered; never modify
the runner to add one.

## 1. Contract (non-negotiable)

- Folder `jobhunter/collectors/<name>/` containing `collector.py` (+ `__init__.py`).
- `collector.py` exposes:
  - `NAME: str` — **must equal the folder name** (validated at load).
  - `run() -> int` — entry point; exit code 0 = success, 1 = pipeline error,
    130 = KeyboardInterrupt (map via the shared `run_collector` wrapper).
- Implementation pattern:

```python
from jobhunter.common.pipeline import run_collector

def run() -> int:
    return run_collector(run_pipeline)

def run_pipeline(now: datetime | None = None) -> int:
    ...
```

- `run_pipeline(now=None)` takes an optional clock so tests can pin time;
  production passes nothing.
- Imports: absolute for `jobhunter.common.*`, **relative for sibling modules**
  (`from .parser import ...`) so they can never shadow global names.
- stdlib only — no third-party deps (no requests/bs4/pytest).

## 2. Module decomposition (mirror this layout)

```
jobhunter/collectors/<name>/
├── __init__.py      # one-line docstring
├── collector.py     # pipeline steps A–H, crawl loop, normalization
├── fetcher.py       # URL builders + page-level parsing (counters/pagination)
├── parser.py        # listing-card + detail-page parsing, date logic
└── filters.py       # collector-specific evaluate_<name>()
```

Keep `fetcher.py` free of network code — fetching lives in
`jobhunter.common.http` (`fetch_text(url, throttle=...)`, raises `FetchError`
after retries; `DomainThrottle(min_interval=1.0)` for politeness).

## 3. Shared helpers — reuse, don't reimplement

Before writing anything, check what already exists:

- `jobhunter/common/http.py` — `fetch_text`, `DomainThrottle`, `FetchError`.
- `jobhunter/common/pipeline.py` — `run_collector`, `load_config(root)`,
  `apply_filters`, `export_jobs`, `print_step`, `print_summary`.
- `jobhunter/common/storage.py` — `evaluate(job, cfg, now)` (deterministic
  rejection reasons), `ingest(jobs, cfg, db_path, now)` (SQLite upsert +
  `passed_filters` flag), `dedup_key`.
- `jobhunter/common/keywords.py` — `keyword_matches(job, keywords)`
  (skills-aware: title + company + skills).
- `jobhunter/common/dates.py` — `needs_detail_fetch(job, parse_age, now=...)`,
  `estimate_posted_at(job, now, parse_age)`.
- `jobhunter/common/jobs.py` — stable `job_key`.
- `jobhunter/root.py` — `require_root()` (env var `JOB_HUNTER_ROOT`).

If a new collector needs logic a second collector could also use (as
`keywords.py`/`dates.py` were), extract it into `jobhunter/common/` and have
both collectors import it — never copy-paste between collectors.

### Shared job schema (what normalize must produce)

`source, source_id, title, company, url, location, category, regions,
posted_at, salary_text, salary_value, seniority, contract` plus optional
`work_format, skills, posted_text, description, raw` (the raw parsed card).
`source_id` is the site's own job ID as a string — it's the crawl-level
dedup identity. Extra site-specific fields are fine; missing schema fields
should be `None`/`""`/`[]`, not absent.

## 4. HTML parsing strategy (verified across multiple sites)

- Regex over raw HTML with helper `_clean(fragment)`: strip tags,
  `html.unescape`, collapse whitespace. Guard every regex with a
  presence check; missing fields stay `None`/`""` (omit detail keys rather
  than storing empties).
- **Malformed items are skipped with a warning, never fatal**:
  `WARNING: could not parse a <site> listing card <id>; skipping`.
- Pitfalls that have actually bitten on real boards — check for each new site:
  - **Nested spans break lazy `.*?</span>`** — badge bodies contain nested
    `<span>`s. Write a depth-tracking scanner (`_iter_badge_spans` in devbg)
    that yields only complete top-level elements.
  - **Duplicated mobile/desktop markup** — tech stacks often render twice
    (`hide-for-small` + `mobile-only`); dedupe by name, preserve order.
  - **Hidden text & tooltips inside value badges** — salary badges carry a
    hidden label span and a tooltip div; strip both before extracting the
    value.
  - **Detail-page sidebars** — related-jobs blocks reuse the same badge/card
    markup. Scope parsing to the main content region (e.g. stop scanning at
    the apply-button/description boundary) or the sidebar leaks in.
  - **Entity-encoded pagination** (`&#038;` in hrefs, `#038;` artifacts in
    anchors) — always **build** pagination URLs with `urllib.parse.urlencode`;
    never scrape them from the page.
  - **Values living only in icon `alt` text** — check both visible text and
    `alt` when extracting badge values.
- Verify every markup assumption against **real saved HTML** (save fetches
  into files under a scratch dir and iterate the parser against them) before
  writing the collector. Don't parse from memory of the site.

## 5. Dates

- If listing dates lack a year ("17 дек."), infer the year as the nearest
  occurrence of that (month, day) **at or before today**, comparing
  `.date()` only (avoids timezone drift pushing same-day posts back a year);
  handle the year-boundary wrap (a December date seen in January belongs to
  the previous year). Reject impossible dates (31 фев) → `None`.
- Never treat an unparseable/missing date as "stale" — leave it `None` so the
  deterministic pass rejects it as `posting_date_unknown`.
- Fetch detail pages only for **ambiguous** jobs (date < 1 day old or
  unparseable) via `needs_detail_fetch`; estimate `now − age` floored to
  midnight for unambiguously stale ones via `estimate_posted_at`. This keeps
  request volume proportional to fresh jobs.
- Detail dates are usually date-only → normalize to midnight UTC ISO.

## 6. Crawl strategy (per keyword search)

- One search request per `include_keyword` (OR semantics), union results by
  `source_id` across keywords.
- Throttle: `DomainThrottle(min_interval=1.0)`.
- Stop conditions, in priority: (1) a results-counter total if the site
  exposes one (`total_pages = ceil(total / per_page)`); (2) first card older
  than `posted_within_days` **on pages 2+ only** — page 1 is often not
  newest-first (premium/pinned jobs), so never stop on a stale page-1 card;
  (3) empty page / no-results state; (4) a hard `MAX_PAGES_PER_KEYWORD` cap
  as a malformed-paginator guard.
- FetchError on the **first** page propagates (keyword failed); later-page
  failures log a warning and end that keyword's crawl gracefully. If all
  keywords fail → exit 1 and preserve previous outputs (write nothing).
- Zero jobs collected → warning + exit 1.

## 7. Filters

- Prefer a thin `evaluate_<name>()` that delegates to shared
  `storage.evaluate()` and only adjusts what the site's search semantics
  contradict. The shared evaluate() keyword check only covers title+company;
  if the site's search also matches skills/description, gate with
  `keyword_matches()` first and drop the shared `no_include_keyword_match`
  reason when skills match.
- Shared evaluate() semantics to rely on (don't duplicate them):
  - empty allowed-lists are no-ops (category/contract/seniority/locations);
  - unknown salary + configured `minimum_salary_value` →
    `salary_below_minimum_or_unknown` (conservative; correct when the site
    exposes no numeric salary — keep `salary_value = None` rather than
    guessing);
  - unknown `posted_at` + `posted_within_days` → `posting_date_unknown`;
    future-dated posts (>24h ahead) are rejected too.
- Location/region mapping: if the site's cards lack region info, derive
  deterministic values after parsing **and after detail merges** (e.g.
  office/hybrid → `"<city>, <country>"` + `regions=["Europe"]`, remote →
  `"Remote"`). Make the derivation idempotent. Ask the user before choosing
  a mapping — this is a judgment call, not a parse fact.

## 8. Pipeline skeleton (steps A/C/E/F/G/H)

Copy the structure of `jobhunter/collectors/jsgurujobs/collector.py` (or
devbg). Steps: A fetch + date resolution + raw snapshot
(`data/raw/<name>/latest.json`), C keyword matching, E deterministic filters
(`apply_filters`), F `ingest` to SQLite, G `export_jobs` (all_jobs,
keyword_matches, shortlist, rejected_jobs — note these files are **shared
across sources**; the payload is overwritten per source, matching existing
behavior), H `print_summary`. All writes atomic (temp file → rename).
`run_pipeline` must not crash on a single bad job — the per-card skip rules
in §4 apply end to end.

## 9. Tests (`tests/<name>/`, unittest only — pytest is NOT installed)

Mirror `tests/jsgurujobs/` and `tests/devbg/`:

- `tests/<name>/__init__.py` (required for discovery) + `test_<name>.py`.
- Build HTML **fixture helpers** (`_card`, `_listing`, `_detail`, ...) that
  mirror the real markup including its quirks (nested spans, duplicated
  stacks, tooltips). Add tests for every parsing quirk discovered during
  exploration — that's the regression net for the next site change.
- Pin a fixed `NOW` datetime; never depend on the real clock.
- Stub network with `mock.patch.object(collector, "fetch_text", ...)` —
  patch the collector module's imported name, not `jobhunter.common.http`.
- End-to-end: temp dir as repo root via `mock.patch.dict("os.environ",
  {"JOB_HUNTER_ROOT": ...})`, write a temp `config/filters.json`, capture
  stdout/stderr, call `run_pipeline(now=NOW)`, then assert on the exported
  JSON files and the SQLite rows.
- Cover: URL building, counter parsing, each badge/field variant, date edge
  cases (wrap, garbage, impossible), pagination stops (counter stop, stale
  stop on page 2+, empty page, first-page FetchError propagates, later-page
  graceful), error exits (no config, all-fetch-fail → 1 + outputs
  preserved), exit 130 on KeyboardInterrupt.
- Run with: `python3 -m unittest discover -s tests -v`.
- Also add the new collector package to `ENTRY_POINTS` in
  `tests/test_no_path_mutation.py`.

## 10. Live smoke test protocol (before declaring done)

1. First verify live markup with small targeted fetches (counter totals, one
   card, one detail page) — cheap, catches fixture drift.
2. **Back up `data/`** (`cp -a data /tmp/opencode/data-backup-...`) — the run
   overwrites shared `data/processed/*.json` and mutates the tracked
   `data/jobs.sqlite3`.
3. Run: `JOB_HUNTER_ROOT=<repo> python3 -m jobhunter.runner --collector <name>`
   (note the `--collector` flag).
4. Inspect outputs: counts, location/region distributions, posted-date
   distribution (no future dates), rejection-reason tally, spot-check a few
   jobs against the live site.
5. **Restore the user's pre-test `data/`** from the backup unless they asked
   for the data (check `git status` first — the db may carry uncommitted user
   changes). `data/raw/` and `data/processed/` are gitignored; the sqlite db
   is tracked.

## 11. Docs

Update the collector tree in `README.md` (both the collectors listing and the
tests listing). Don't touch unrelated user-modified files (`config/filters.json`
may be user-edited; don't revert or commit it).

## Checklist

- [ ] Markup facts verified against real saved HTML
- [ ] `NAME` == folder name; `run()` returns int; exit codes 0/1/130
- [ ] Shared helpers reused; anything reusable extracted to `jobhunter/common/`
- [ ] Malformed items skipped, not fatal; no site assumptions unverified
- [ ] Filters delegate to shared `evaluate()`; keyword gate matches site semantics
- [ ] Crawl: throttle, counter/stale/empty stops, first-page error propagates
- [ ] `tests/<name>/` complete; `python3 -m unittest discover -s tests -v` green
- [ ] `test_no_path_mutation.py` ENTRY_POINTS updated; README tree updated
- [ ] Live smoke test done, user's `data/` restored