# Job Hunter — RemoteJobDaily Manual Update Pipeline

A manually-executed pipeline to collect, normalize, search, filter, and export jobs from RemoteJobDaily.

## Requirements

- Python 3.10+
- No third-party packages required

## Quick Start

```bash
# Run the complete pipeline
python3 scripts/update_jobs.py

# Review your final job list
cat data/processed/shortlist.json | python3 -m json.tool
```

## Pipeline Steps

The pipeline executes 8 steps in order:

1. **Fetch** — Download latest jobs from RemoteJobDaily
2. **Refresh shards** — Download search-index shards for keyword matching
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
```
data/processed/shortlist.json
```
Jobs that passed all filters.

### All Outputs
```
data/processed/all_jobs.json          — All normalized jobs
data/processed/keyword_matches.json   — Jobs matching include_keywords
data/processed/shortlist.json         — Jobs passed all filters ⭐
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

### Known Differences from Website

The website uses only shard-index matching. Our implementation additionally checks title/company text, which can find a few extra matches (e.g., +12 React matches vs 287 on the website).

## Database

The SQLite database at `data/jobs.sqlite3` stores:

- All jobs ever fetched (never deleted)
- Deduplication by source ID with URL fallback
- `first_seen` timestamp (preserved across runs)
- `last_seen` timestamp (updated each run)
- Filter pass/fail status with rejection reasons

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

All 39 tests should pass.

## Troubleshooting

### "Could not find embedded `const D = {...};` dataset"

The website structure changed. Check:
- The page at https://remotejobdaily.com/jobs still loads
- The embedded dataset is present in page source
- Update the parser in `src/remotejobdaily/source.py` if needed

### "Failed to download search-index shards"

Network or website issue:
- Check your internet connection
- Try again later
- The pipeline will stop safely without corrupting previous data

### "No jobs found"

The page loaded but contains no jobs:
- This is unusual and likely indicates a parsing issue
- Check the HTML snapshot at `data/raw/remotejobdaily/jobs_snapshot.html`
- Previous outputs are preserved on failure

### Are previous outputs preserved after a failed run?

Yes:
- The pipeline never deletes existing files on failure
- All writes are atomic (temp file → rename)
- Database state is preserved even if export fails

## Project Structure

```
job-hunter/
├── scripts/
│   ├── update_jobs.py          # Main pipeline entry point
│   └── validate_search.py      # Search validation utility
├── src/remotejobdaily/
│   ├── source.py               # Fetch and normalize
│   ├── search_index.py         # Search-index implementation
│   └── pipeline.py             # Storage and filtering
├── config/
│   └── filters.json            # Filter configuration
├── tests/
│   ├── test_update_pipeline.py # 30 pipeline tests
│   ├── test_pipeline.py        # Core pipeline tests
│   └── test_search_index.py    # Search-index tests
├── data/
│   ├── raw/remotejobdaily/     # Raw snapshots and shards
│   ├── processed/              # Exported JSON files
│   └── jobs.sqlite3            # History database
└── README.md                   # This file
```

## Scope

This implementation:

✅ Fetches and stores jobs manually (no scheduler)  
✅ Preserves RemoteJobDaily's search-index format  
✅ Applies all configured filters deterministically  
✅ Exports JSON with atomic writes  
✅ Tracks job history with deduplication  

This implementation does NOT:

❌ Run automatically on a schedule  
❌ Fetch full job descriptions  
❌ Use AI evaluation  
❌ Compare jobs against a CV  

## License

Personal research project.