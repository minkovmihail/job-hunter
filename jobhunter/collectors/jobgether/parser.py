"""API-response parsing for the Jobgether collector.

The official JSON API returns one object per offer with identity fields
(id, title, url — malformed offers are skipped with a warning, never
fatal), a comma-separated coarse-to-specific location string (first token
= continent → regions), a full ISO postedAt timestamp, experience and
contractType as verbatim strings, jobFunctions (→ skills) and an optional
free-text salaryRange (never parsed to a number). No detail-page fetches:
the envelope carries the exact posted timestamp.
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

    Returns None (with a warning) for entries lacking the identity fields
    (id, title, http(s) url) — the crawl loop skips them without failing
    the run. All other fields are optional and degrade to empty/None.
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

    The first token is the continent; "Anywhere" means worldwide.
    Unknown/empty strings map to [] (region-unclassified, conservative).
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

    Not used by the collector (salary_value stays None — the conservative
    unknown-salary rule applies); kept as the verified reference for the
    range format.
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
