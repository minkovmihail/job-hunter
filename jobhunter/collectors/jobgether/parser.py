"""API-response parsing for the Jobgether collector.

The official JSON API (``/astroapi/ai/jobs.json``) returns one object per
offer with this shape (verified against live responses):

    {
      "id": "6b2b24d929a150d73599989d",
      "title": "Angular Engineer",
      "company": "Lean Focus",
      "url": "https://jobgether.com/offer/<id>-<slug>",
      "location": "United States",              # comma-separated geo tokens
      "remote": "Full Remote",                  # "Full Remote" (only value today)
      "contractType": "Full time",              # "Full time" | "Freelance" | ...
      "experience": "Senior (5-10 years)",      # "" when the offer has none
      "jobFunctions": ["Angular Developer"],    # role tags, may be empty
      "postedAt": "2026-12-23T01:33:13.697Z",   # full ISO timestamp
      "salaryRange": "100000-120000 USD"        # only when the API was
                                                 # called with salary filters
                                                 # (most calls: absent)
    }

Field rules:

- ``id``/``title``/``url`` are the identity: a malformed offer (missing
  id, title, or a non-http(s) url) is skipped with a warning, never
  fatal. ``id`` is duplicated on the wire when the same offer matches
  several search terms; dedup happens by id in the crawl.
- ``location`` values are comma-separated geographic tokens ordered from
  coarse to specific ("Europe, European Union, EMEA, Spain", "Anywhere,
  United States"). The continent token (first) maps to the shared
  ``regions``; the full string is preserved under ``location_geo`` and
  ``raw``.
- ``postedAt`` is a full ISO timestamp (``...Z``); unparseable or missing
  values degrade to ``posted_at=None`` (never treated as stale — the
  deterministic pass rejects them as posting_date_unknown).
- ``experience`` is a human string ("Senior (5-10 years)",
  "Expert & Leadership (>10 years)", "Mid-level (2-5 years)"); it is kept
  verbatim as ``seniority``.
- ``jobFunctions`` becomes ``skills`` so the shared skills-aware
  keyword gate (``jobhunter.common.keywords.keyword_matches``) matches
  skills-only keyword hits (the API's keyword search covers them).
- ``salaryRange`` is a free-text range ("48000-72000 EUR", "65760-65760
  USD"); no numeric value is extracted, so ``salary_value`` stays None
  (the shared evaluate() applies the conservative
  salary_below_minimum_or_unknown rule when a minimum is configured).

No detail-page fetches exist: the API envelope already carries the exact
posted timestamp, and offer pages are Cloudflare-protected (HTTP 403)
anyway.
"""
from __future__ import annotations

import re
import sys
from typing import Any

from jobhunter.common.storage import parse_posted

__all__ = ["parse_offer", "parse_salary_range", "salary_text"]

# "48000-72000 EUR" / "65760-65760 USD" / "100000-120000 USD"
_SALARY_RANGE_RE = re.compile(r"^\s*([0-9][0-9.,]*)\s*-\s*([0-9][0-9.,]*)\s+([A-Z]{3})\s*$")


def _clean(value: Any) -> str:
    """Normalize a string field; non-strings become ""."""
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    return value.strip()


def parse_offer(raw: Any) -> dict[str, Any] | None:
    """Parse one API job object into a partial job dict, or None.

    Returns None (with a warning on stderr) for entries that lack the
    identity fields (id, title, url) or carry a non-http(s) url — the
    crawl loop skips them without failing the run. All other fields are
    optional and degrade to empty/None.
    """
    if not isinstance(raw, dict):
        print("WARNING: could not parse a jobgether API job; skipping", flush=True)
        return None

    job_id = _clean(raw.get("id"))
    title = _clean(raw.get("title"))
    url = _clean(raw.get("url"))
    if not job_id or not title or not url.startswith(("http://", "https://")):
        print(f"WARNING: could not parse a jobgether API job ({job_id!r}); skipping",
              file=sys.stderr, flush=True)
        return None

    location_geo = _clean(raw.get("location"))
    posted_at = parse_posted(raw.get("postedAt"))
    experience = _clean(raw.get("experience"))
    contract = _clean(raw.get("contractType"))
    functions = [
        _clean(f) for f in raw.get("jobFunctions") or []
        if _clean(f)
    ]

    return {
        "source_id": job_id,
        "title": title,
        "company": _clean(raw.get("company")),
        "url": url,
        "location_geo": location_geo,
        "regions": _derive_regions(location_geo),
        "posted_at": posted_at.isoformat() if posted_at else None,
        "salary_text": salary_text(raw.get("salaryRange")),
        "salary_value": None,  # free-text range; never guessed (conservative)
        "seniority": experience or None,
        "contract": contract or None,
        "work_format": _clean(raw.get("remote")) or None,
        "skills": functions,
        "raw": raw,
    }


def _derive_regions(location_geo: str) -> list[str]:
    """Map a location geo string to the shared schema's ``regions``.

    The first geo token is the continent ("Europe", "North America",
    "South America"); "Anywhere" means the offer is open worldwide.
    Unknown/empty strings map to an empty list (the shared filter pass
    then treats the offer as region-unclassified — the same conservative
    behavior as jsgurujobs' unclassified locations). Idempotent: a
    non-string or empty input returns [].
    """
    tokens = [t.strip() for t in (location_geo or "").split(",")]
    first = next((t for t in tokens if t), "")
    if not first:
        return []
    if first.lower() in ("anywhere", "worldwide"):
        return ["Worldwide"]
    return [first]


def salary_text(value: Any) -> str:
    """Normalize the API's free-text salaryRange into salary_text.

    "48000-72000 EUR" stays as-is; missing/None becomes "".
    """
    text = _clean(value)
    return text


def parse_salary_range(value: Any) -> tuple[float | None, float | None]:
    """Parse "48000-72000 EUR" into (min, max) numbers, or (None, None).

    Not used by the collector itself (salary_value stays None — the site
    mixes currencies and the conservative unknown-salary rule applies),
    but kept as the verified reference for the range format.
    """
    text = _clean(value)
    match = _SALARY_RANGE_RE.match(text)
    if not match:
        return None, None

    def _num(s: str) -> float | None:
        try:
            return float(s.replace(",", ""))
        except ValueError:
            return None

    return _num(match.group(1)), _num(match.group(2))
