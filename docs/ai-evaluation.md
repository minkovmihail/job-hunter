# AI Evaluation — Stage 2: Location, Language & Profile Fit

Stage 2 reads shortlisted jobs **directly from the SQLite history database**
(`data/jobs.sqlite3`, rows whose latest filter evaluation passed, opened
read-only), downloads each job's full description from the original job board,
and asks the configured AI model to evaluate it. It never re-runs stage 1 and
never fetches job boards for anything beyond descriptions.

The model evaluates each job in three areas:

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

## Running it

```bash
# Full run: download descriptions (8 concurrent workers) + AI evaluation
./run_evaluate_job_locations.sh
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

Exit codes: `0` evaluation completed, `1` input/config error, no
downloadable descriptions, or AI config error.

## How it works

### Phase 1 — concurrent download

Shortlisted jobs are read from the database (read-only; newest-posted first)
and their descriptions are downloaded with a `ThreadPoolExecutor` (default 8
workers). A per-domain throttle (max 2 concurrent requests, 0.5 s minimum
interval) keeps requests polite, and requests carry browser-style headers.

The download is robust: temporary errors (HTTP 429, 5xx, timeouts, network
errors) are retried up to 3 times with exponential backoff, honoring
`Retry-After` when the server sends it. Permanent failures (401/403/404/410)
are reported and **never** retried or bypassed. Each job record carries a
machine-readable `error_kind` (`http_403`, `http_429`, `timeout`, `network`,
`cookie_wall`, `javascript_required`, `missing_description`,
`embed_shell_unrecovered`, `source_api_*`, …) plus the HTTP status and retry
count, so failures are diagnosable from
`description_download_report.json`.

**Source providers** are consulted before any HTML fetch, for sources that
publish an official public agent API instead of downloadable HTML.
jobgether.com's pages sit behind Cloudflare (plain fetches get 403), so its
descriptions are fetched from the official public MCP server
(`/astroapi/ai/mcp`, `getJob` tool, no auth) — plain text/Markdown, never
HTML. Provider successes are cached like any other description; provider
failures fall through to the normal HTML download path and are recorded with
a `source_api_*` error kind (never treated as permanent failures).

**Extraction** is attempted in order of reliability:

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
rejected, never treated as valid descriptions.

**Completeness guard + ATS-embed recovery.** Some employer pages are thin
shells whose real description is rendered client-side by an embedded ATS
(Greenhouse, Lever, Ashby, Workday, …). After extraction, a completeness
check flags suspicious results (shell/`Loading...` markers, tiny text on a
large page, ATS embeds with a short extraction) — trusted methods
(JSON-LD, microdata, platform selectors) are never flagged. When an
extraction is suspicious, the downloader attempts **generic ATS-embed
recovery**: it collects ATS URLs referenced by the shell page, fetches each
(through the shared fetch primitive, within a bounded budget), and does a
second hop through fetched ATS loader scripts to find the real embed URL.
Single-job embed endpoints are preferred over board/listing pages. When
recovery succeeds, the recovered text replaces the shell text; when it
fails, the job is marked `embed_shell_unrecovered` and routed to review
instead of letting the AI evaluate a shell extraction. All recovery fetches
are public content — access restrictions are never bypassed.

**Headless-browser fallback.** When a page genuinely requires JavaScript (an
app shell with a `<noscript>` notice or JS-only roots), the script optionally
renders it once with an existing local Chromium/Chrome installation
(`--headless=new --dump-dom`) before giving up. This is gated by the
`JOB_HUNTER_BROWSER_RENDER` environment variable (`0` disables it) and only
ever used for `javascript_required` pages — never to bypass access
restrictions. If rendering is unavailable, the job is classified for manual
review instead.

### Phase 2 — sequential AI evaluation

Each description is sent, one at a time and in order, to the model configured
in `config/llm.json` (an OpenAI-compatible `/chat/completions` endpoint).
The model receives the job title, company, location metadata, your configured
location preferences, the languages you speak, your candidate profile
description, and the full description, and must return structured JSON with
three sub-verdicts (`location`, `language`, `profile_fit`), each with
decision (`compatible` / `incompatible` / `uncertain`), reasoning, and exact
quotes as evidence.

Safety rails around the model's answer:

- The **top-level decision is computed deterministically** from the
  sub-decisions (incompatible > uncertain > compatible), so a model that
  contradicts its own sub-verdicts cannot slip a rejection or approval past
  the combination rule.
- **Every evidence quote is verified** against the description text;
  unverifiable quotes are discarded with a warning.
- A restriction flag contradicted by a `compatible` location sub-verdict is
  downgraded to `uncertain`.
- When in doubt the model must prefer `uncertain` over rejecting.

The AI endpoint, model, and runtime settings are read **only** from
`config/llm.json` (see below); nothing is hardcoded or invented, and
`opencode.json` is never consulted at runtime. AI failures are recorded as
errors (never treated as compatible) and are retried on the next run.

## LLM configuration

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
| `temperature` | no | Sampling temperature, 0–2 (default 0.0) |
| `timeout_seconds` | no | Per-request timeout (default 300) |
| `max_retries` | no | Controlled retries on malformed/failed response (default 1) |
| `languages` | no | Languages the candidate speaks; jobs requiring any other language are rejected (default `["English"]`) |
| `profile_description` | no | Free-text candidate profile the AI compares job descriptions against (default `""` = profile check always uncertain) |

The file must exist and be valid; if it is missing or incomplete the script
fails fast with a clear message instead of falling back to anything.

## Caching

- **Descriptions** are cached by content hash + stable job id (`source_id`,
  falling back to URL) + downloader cache version. A cached description is
  reused when the URL is unchanged; `--refresh` forces re-download;
  `--skip-download` skips the download phase entirely. A failed re-download
  never destroys a previously successful description.
- **Failed downloads** are remembered too: permanent failures (403/404/…)
  are skipped on later runs instead of re-fetching the same dead link, while
  temporary failures (429/5xx/timeouts/network) are retried automatically on
  the next run. `--refresh` retries everything.
- **Evaluations** are cached by job id + description content hash + config
  hash (of your location preferences) + profile hash (of your languages +
  profile description) + prompt version. Changing `config/filters.json`
  locations/regions, `config/llm.json` languages/profile_description,
  updating a description, or bumping the prompt version automatically
  triggers re-evaluation. `--reevaluate` forces it unconditionally.

## Output files

```
data/processed/job_descriptions.json            — Descriptions + metadata (all jobs)
data/processed/description_download_report.json — Per-job download status/errors
data/processed/location_evaluations.json        — Full AI evaluation state (cache source)
data/processed/location_approved.json           — decision: compatible on all checks ⭐
data/processed/location_rejected.json           — decision: incompatible on any check
data/processed/location_review.json             — uncertain / AI errors / missing descriptions
data/processed/results.html                     — Pretty HTML report (all three sections) ⭐
```

All exports preserve every original job field, attach the description text,
and are written atomically. Each evaluated record carries the full
`location_evaluation` object (per-check sub-verdicts for `location`,
`language` and `profile_fit`, plus the combined `decision`), and rejected
jobs a `decision_reason` string naming the failing check(s). Jobs with no
downloadable description or AI errors always land in `location_review.json`
for manual review.

## HTML report (`results.html`)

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

## What the AI checks (and does not check)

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

## Known extraction limitations

- Some job boards block automated requests (HTTP 403) or serve content only
  via JavaScript; those jobs appear as download failures and go to review.
  Sources with an official public agent API (currently jobgether.com, via
  its MCP `getJob` tool) are instead served from that API, so their
  descriptions download successfully.
- Employer pages that are thin ATS-embed shells are handled by the
  completeness guard + ATS-embed recovery; when recovery fails
  (`embed_shell_unrecovered`), the job goes to review rather than being
  evaluated on shell content.
- HTML structure varies per board, so extraction falls back to a generic
  render when no structured description container exists; very sparse pages
  are rejected rather than misreported.
- The AI's judgment is a filter, not a guarantee: ambiguous listings are
  routed to `location_review.json` for human review by design.