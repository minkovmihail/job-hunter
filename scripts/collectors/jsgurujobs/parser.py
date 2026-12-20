"""HTML parsing for jsgurujobs.com listing and detail pages.

Site-specific behavior (verified by manual exploration):

- The /jobs listing renders job cards inside
  ``<div class="p-4 sm:p-6 min-w-0 bg-white">`` blocks. Per card:
    * title: ``<a href="https://jsgurujobs.com/jobs/<id>">`` inside an h3
    * company: ``<p class="mt-1 text-sm text-gray-500 break-words">``
    * meta spans (location, contract type, salary text) in a
      ``flex flex-wrap gap-x-4`` div
    * badges: "🌍 Remote" (work format) plus a region badge
      (Worldwide / EU / LATAM / ...)
    * skill chips (gray pills) — used as the site's own tags
    * relative posted date: ``<span class="text-xs text-gray-400">``
      ("5 hours ago", "4 days ago", "1 week ago", ...)
    * optional truncated description
- Job IDs are numeric and appear in the URL path (``/jobs/796``), so they
  are stable per posting.
- Detail pages (``/jobs/<id>``) expose exact metadata as dt/dd pairs
  (Location, Job Type, Work Format, Salary, Posted) where Posted is a
  date-only value like "December 20, 2026" (no time component), plus the
  full description inside a ``prose`` div.
- Cards beyond the last page render a "No jobs found" empty state with
  zero cards.

All parsing is regex-based over raw HTML (stdlib only); malformed cards
are skipped with a warning rather than crashing the run.
"""
from __future__ import annotations

import html as html_lib
import re
from datetime import datetime, timedelta, timezone
from typing import Any

# One listing card. The opening div is the card boundary.
_CARD_RE = re.compile(r'<div class="p-4 sm:p-6 min-w-0 bg-white">(.*?)(?=<div class="p-4 sm:p-6 min-w-0 bg-white">|<!-- Pagination -->|</main>)', re.DOTALL)
_JOB_LINK_RE = re.compile(r'<a href="https://jsgurujobs\.com/jobs/(\d+)"[^>]*>\s*(.*?)\s*</a>', re.DOTALL)
_COMPANY_RE = re.compile(r'<p class="mt-1 text-sm text-gray-500 break-words">(.*?)</p>', re.DOTALL)
_META_BLOCK_RE = re.compile(
    r'<div class="mt-2 flex flex-wrap gap-x-4 gap-y-1 items-center text-sm text-gray-500">(.*?)</div>',
    re.DOTALL,
)
_META_SPAN_RE = re.compile(r'<span>(.*?)</span>', re.DOTALL)
_BADGE_RE = re.compile(
    r'rounded text-xs font-medium bg-\w+-100 text-\w+-800">(.*?)<', re.DOTALL
)
_SKILL_RE = re.compile(
    r'rounded-full text-xs font-medium bg-gray-100 text-gray-800">\s*(.*?)\s*</span>',
    re.DOTALL,
)
_REL_DATE_RE = re.compile(r'<span class="text-xs text-gray-400">(.*?)</span>', re.DOTALL)
_DESC_RE = re.compile(
    r'<div class="mt-4 text-sm text-gray-600 break-words sm:ml-16">(.*?)</div>', re.DOTALL
)
_EMPTY_STATE_RE = re.compile(r'No jobs found', re.IGNORECASE)

# Detail page structures.
_DETAIL_TITLE_RE = re.compile(r'<h1[^>]*>(.*?)</h1>', re.DOTALL)
_DETAIL_COMPANY_RE = re.compile(r'<p class="mt-1 text-lg text-gray-500 break-words">(.*?)</p>', re.DOTALL)
_DETAIL_DD_RE = re.compile(r'<dt[^>]*>(.*?)</dt>\s*<dd[^>]*>(.*?)</dd>', re.DOTALL)
_DETAIL_DESC_RE = re.compile(
    r'px-4 py-5 sm:p-6 prose[^"]*">(.*?)</div>\s*</div>', re.DOTALL
)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _clean(fragment: str) -> str:
    """Strip tags, decode entities, and collapse whitespace."""
    text = _TAG_RE.sub(" ", fragment)
    text = html_lib.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def parse_listing(html: str) -> list[dict[str, Any]]:
    """Parse job cards from a /jobs listing page.

    Returns a list of partial job dicts (source_id, title, company, url,
    location, contract, salary_text, work_format, regions, skills,
    posted_text, posted_at, description). Cards that cannot be parsed are
    skipped; an empty list means "no results on this page".
    """
    if _EMPTY_STATE_RE.search(html):
        return []

    jobs: list[dict[str, Any]] = []
    for match in _CARD_RE.finditer(html):
        card = match.group(1)
        job = _parse_card(card)
        if job is None:
            print("WARNING: could not parse a jsgurujobs listing card; skipping", flush=True)
            continue
        jobs.append(job)
    return jobs


def _parse_card(card: str) -> dict[str, Any] | None:
    """Parse a single card; return None when the card lacks a job link."""
    link = _JOB_LINK_RE.search(card)
    if not link:
        return None
    source_id, title = link.group(1), _clean(link.group(2))
    if not title:
        return None

    company_match = _COMPANY_RE.search(card)
    company = _clean(company_match.group(1)) if company_match else ""

    location = contract = salary_text = ""
    meta_match = _META_BLOCK_RE.search(card)
    if meta_match:
        spans = [_clean(s) for s in _META_SPAN_RE.findall(meta_match.group(1))]
        if spans:
            location = spans[0]
        if len(spans) > 1:
            contract = spans[1]
        if len(spans) > 2:
            salary_text = spans[2]

    badges = [_clean(b) for b in _BADGE_RE.findall(card)]
    work_format = ""
    regions: list[str] = []
    for badge in badges:
        if badge.startswith("🌍"):
            work_format = "remote"
        elif badge:
            regions.append(badge)

    skills = [_clean(s) for s in _SKILL_RE.findall(card)]

    date_match = _REL_DATE_RE.search(card)
    posted_text = _clean(date_match.group(1)) if date_match else ""

    desc_match = _DESC_RE.search(card)
    description = _clean(desc_match.group(1)) if desc_match else ""

    return {
        "source_id": source_id,
        "title": title,
        "company": company,
        "url": f"https://jsgurujobs.com/jobs/{source_id}",
        "location": location,
        "contract": contract,
        "salary_text": salary_text,
        "work_format": work_format,
        "regions": regions,
        "skills": skills,
        "posted_text": posted_text,
        "posted_at": None,
        "description": description,
    }


def parse_relative_age_days(posted_text: str, now: datetime) -> float | None:
    """Convert a relative posting date ("5 hours ago") to an age in days.

    Returns the age in days (float, may be fractional), or None when the
    text cannot be interpreted. The site only emits these forms:
    "N <unit> ago" plus "Just posted"/"Today" style variants.
    """
    text = posted_text.strip().lower()
    if not text:
        return None
    if "just" in text or text in {"today", "now"}:
        return 0.0

    match = re.match(r"^(\d+)\s*(second|minute|hour|day|week|month|year)s?\s+ago$", text)
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2)
    factor = {
        "second": 1 / 86400,
        "minute": 1 / 1440,
        "hour": 1 / 24,
        "day": 1.0,
        "week": 7.0,
        "month": 30.0,
        "year": 365.0,
    }[unit]
    return amount * factor


def relative_age_cutoff(now: datetime, days: float) -> datetime:
    """UTC datetime ``days`` before ``now`` (used for age comparisons)."""
    return now - timedelta(days=days)


def parse_detail(html: str) -> dict[str, Any]:
    """Parse exact metadata from a /jobs/<id> detail page.

    Returns partial fields: title, company, location, contract, salary_text,
    work_format, regions, skills, posted_at (ISO date at 00:00 UTC, or
    None), description (full text). Missing fields are omitted/None.
    """
    result: dict[str, Any] = {}

    title_match = _DETAIL_TITLE_RE.search(html)
    if title_match:
        result["title"] = _clean(title_match.group(1))
    company_match = _DETAIL_COMPANY_RE.search(html)
    if company_match:
        result["company"] = _clean(company_match.group(1))

    fields = {name.strip().casefold(): value for name, value in
              ((n, v) for n, v in _DETAIL_DD_RE.findall(html))}
    if "location" in fields:
        result["location"] = _clean(fields["location"])
    if "job type" in fields:
        result["contract"] = _clean(fields["job type"])
    if "work format" in fields:
        work_raw = fields["work format"]
        work = _clean(work_raw)
        result["work_format"] = "remote" if work.startswith("🌍") else work
        # Region badges are the non-emoji spans of the Work Format dd.
        badge_spans = [
            _clean(b)
            for b in re.findall(r"<span[^>]*>(.*?)</span>", work_raw, re.DOTALL)
        ]
        regions = [b for b in badge_spans if b and not b.startswith("🌍")]
        if regions:
            result["regions"] = regions
    if "salary" in fields:
        salary = _clean(fields["salary"])
        if salary and salary.casefold() not in {"not specified", "unknown"}:
            result["salary_text"] = salary
    if "posted" in fields:
        posted = _parse_detail_date(_clean(fields["posted"]))
        if posted is not None:
            result["posted_at"] = posted

    desc_match = _DETAIL_DESC_RE.search(html)
    if desc_match:
        text = _clean(desc_match.group(1))
        if text:
            result["description"] = text

    return result


def _parse_detail_date(text: str) -> str | None:
    """Parse a detail-page Posted value ("December 20, 2026") to ISO date.

    Detail dates carry no time component, so they are normalized to
    midnight UTC. Returns None when unparseable.
    """
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
            return dt.isoformat()
        except ValueError:
            continue
    return None
