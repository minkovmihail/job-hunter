# Pipeline — Stage 1: Collect & Filter

Stage 1 collects jobs from job boards, applies deterministic filters, stores
results in SQLite, and exports JSON. It is fully manual (no scheduler).

## The collector runner

`scripts/update_jobs.py` is a thin entry point for the generic runner
(`jobhunter/runner.py`). The runner discovers collectors in
`jobhunter/collectors/<name>/` and runs each one, or a single named collector
via `--collector NAME` (repeatable). `--list` prints available collectors.

Exit codes: `0` all selected succeeded, `1` failure, `2` unknown collector,
`130` interrupted.

### Collector contract

Every collector lives in `jobhunter/collectors/<name>/` and provides a
`collector.py` exposing:

- `NAME`: a string equal to the folder name
- `run() -> int`: the collection pipeline, returning an exit code

The runner picks new collectors up automatically — **never modify the runner
to add a collector**. See [Adding a new collector](development.md#adding-a-new-collector).

### Built-in collectors

| Collector | Site | How it works |
|-----------|------|--------------|
| `remotejobdaily` | remotejobdaily.com | Fetches the latest jobs page, refreshes search-index shards for configured keywords, applies RemoteJobDaily's own search-index matching (see [Search behavior](#search-behavior-remotejobdaily)) |
| `jsgurujobs` | jsgurujobs.com | Server-rendered HTML listings (`/jobs?search=<keyword>&work_mode=remote&remote_region=worldwide`, 10 per page). Cards carry only relative posted dates, so ambiguous jobs get one detail-page fetch to resolve the exact date. All other filters are local. |
| `devbg` | dev.bg | WordPress + WP Job Manager; only the `s=<keyword>` search parameter exists on the site, so all other filters are local. Office/hybrid jobs become `"<city>, Bulgaria"` and remote jobs `"Remote"`, both with `regions: ["Europe"]` (the site is Bulgarian). |
| `jobgether` | jobgether.com | The HTML site is Cloudflare-protected, so the collector uses the site's official public JSON API (one request per include keyword, OR logic, newest-first). The API returns exact `postedAt` timestamps, so no detail pages are fetched. Every offer is Full Remote → location `"Remote"`; regions come from the offer's first geo token (`Anywhere` = Worldwide). |

All collectors share the same polite fetch behavior (≥1 s between requests to
the same site), the same filter evaluation (`jobhunter/common/storage.py`),
the same SQLite ingest, and the same atomic JSON exports.

## Shared building blocks (`jobhunter/common/`)

| Module | Purpose |
|--------|---------|
| `http.py` | The ONE fetch primitive every collector and stage 2 uses: retries temporary failures (429/5xx/timeouts/network) with jittered exponential backoff (honors `Retry-After`, capped), never retries permanent failures (401/403/404/410), per-domain politeness via `DomainThrottle`, an overall deadline, charset decoding, honest browser-style headers |
| `json_io.py` | Atomic JSON write, load, timestamps, hashing |
| `jobs.py` | Stable job identifier (`job_key`) |
| `keywords.py` | Skills-aware include-keyword gate (title/company/skills) for collectors whose site search covers more than title + company |
| `dates.py` | Detail-fetch decision + `posted_at` estimation |
| `pipeline.py` | Collector scaffolding: step printing, exception → exit-code mapping, config loading, filter pass, export (STEP G), run summary (STEP H) |
| `storage.py` | Deterministic filter evaluation, SQLite schema + ingest, read-only shortlist query |

## Filters

Edit `config/filters.json` to customize the search:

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

### Available filters

- **include_keywords** (OR): jobs must match at least one keyword. The shared
  evaluation searches title + company only; collectors whose site search also
  covers skills/description apply an additional skills-aware gate
  (`jobhunter/common/keywords.py`). RemoteJobDaily also accepts jobs matched
  by its search index.
- **exclude_keywords**: jobs matching these (title/company) are rejected
- **exclude_companies**: substring match against company name
- **locations**: substring match against job location
- **regions**: job must be in one of these regions (`Worldwide` always passes)
- **categories** / **contract_types** / **seniority**: exact (case-insensitive)
  membership checks
- **minimum_salary_value**: numeric minimum; unknown salary counts as below
  minimum
- **posted_within_days**: job must be posted within N days (and not more than
  24 h in the future); unknown dates are rejected

Rejection reasons are recorded per job (e.g. `no_include_keyword_match`,
`location_not_allowed`, `outside_posting_age_window`, `salary_below_minimum_or_unknown`)
and stored in the database.

## Search behavior (RemoteJobDaily)

The RemoteJobDaily collector mirrors the site's actual search-index algorithm:

- **Shard-based matching**: base36 delta-encoded shards from the website are
  re-downloaded on every run (the site's index grows as new jobs are posted,
  so a stale cache would silently drop matches for new jobs)
- **Prefix matching**: matches words starting with query tokens
- **Text matching fallback**: also checks title/company text directly

This means the implementation may find slightly more matches than the
website's search (which uses only shards), but all website matches are
included.

The shard-matching implementation is intentionally **locked**: it mirrors the
site's search JS exactly (verified by parity regression tests against a
Node.js simulator of the site's algorithm). Changes are not planned.

### Known differences from website

The website uses only shard-index matching. The implementation additionally
checks title/company text, which can find a few extra matches.

## Database

The SQLite database at `data/jobs.sqlite3` is the single source of truth:

- All jobs ever fetched (never deleted)
- One table `jobs`, unique on `(source, dedup_key)`; `dedup_key` is the
  source ID with a URL fallback
- `first_seen` timestamp (preserved across runs), `last_seen` (updated each
  run)
- `passed_filters` + rejection reasons from the latest evaluation
- The full normalized job payload in `job_json`

Stage 2 reads shortlisted jobs (`passed_filters=1`, newest-first) from this
database **read-only** — it never modifies it.

## Output files

Each collector run writes (atomically):

```
data/raw/<source>/latest.json          — raw dataset snapshot (per source)
data/processed/all_jobs.json           — all normalized jobs
data/processed/keyword_matches.json    — jobs matching include_keywords
data/processed/rejected_jobs.json      — rejected jobs with reasons
data/jobs.sqlite3                      — complete history database
```

Note: all collectors currently share the same `data/processed/` file names,
so when you run several collectors in one session the last one to run wins
for those JSON files; the SQLite database accumulates all sources.

RemoteJobDaily additionally writes raw snapshots and shards under
`data/raw/remotejobdaily/`.

## Scope

Stage 1:

- ✅ Fetches and stores jobs manually (no scheduler)
- ✅ Preserves RemoteJobDaily's search-index format
- ✅ Applies all configured filters deterministically
- ✅ Exports JSON with atomic writes
- ✅ Tracks job history with deduplication