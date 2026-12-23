"""HTML parsing for dev.bg listing and detail pages.

Site-specific behavior (verified by manual exploration):

- Search-result cards render inside ``<div class="job-list-item ..."
  data-job-id="580648">`` blocks (premium cards carry an extra
  ``is-premium`` class). Per card:
    * company: ``<span class="company-name hide-for-small ">`` plus the
      jobads link ``https://dev.bg/company/jobads/<slug>/`` (the slug is
      the stable detail-page identity)
    * title: ``<h6 class="job-title ...">``
    * posted date: ``<span class="date date-with-icon">`` — Bulgarian,
      year-less ("17 дек." = 17 December; the year is inferred, see
      :func:`parse_listing_date`)
    * badges (``<span class="badge ...">`` inside ``tags-wrap``):
      office/hybrid (pin icon + city text, hybrid adds a
      ``suffix-hybrid`` span), remote ("Fully Remote", green bold),
      salary (blue badge, e.g. "3 000 - 6 000 €" with a hidden-text
      "Нетна заплата" tooltip that must be excluded)
    * skills: ``tech-stack-item`` images whose ``title`` attribute holds
      the skill name; each card renders the stack twice (desktop
      ``hide-for-small`` + ``mobile-only`` copy) → deduplicated, order
      preserved. Cards may truncate with ``+N more`` spans (ignored).
- Detail pages (``/company/jobads/<slug>/``) expose:
    * exact posted date: ``<li class="date-posted"><time
      datetime="2026-12-17">`` (ISO, no time component)
    * title ``<h1 class="job-title">``, company ``<span
      class="company-name ">``, description ``<div class="job_description">``
      (ends before ``apply-button-wrap``)
    * tech-stack images (``title=`` attributes) — only inside the
      ``<div class="tech-stack">`` section (other ``title=`` images are
      logos)
    * the job's own badges: ``<span class="badge ...">`` spans inside the
      main card's ``tags-wrap`` (between the title and the description);
      ``badges-wrap``/``job-card-badge`` blocks belong to the
      *related-jobs* sidebar and must never be parsed.
- Cards beyond the last page render a "Няма резултати" empty state with
  zero cards and no counter.

All parsing is regex-based over raw HTML (stdlib only); malformed cards
are skipped with a warning rather than crashing the run.
"""
from __future__ import annotations

import html as html_lib
import re
from datetime import datetime, timezone
from typing import Any

# One listing card. The opening div is the card boundary; cards run until
# the next card or the end of the results container.
_CARD_RE = re.compile(
    r'<div class="job-list-item[^"]*"\s+data-job-id="(\d+)"\s*>(.*?)(?=<div class="job-list-item[^"]*"\s+data-job-id="|\Z)',
    re.DOTALL,
)
_JOB_LINK_RE = re.compile(r'<a href="https://dev\.bg/company/jobads/([^/"]+)/"')
_COMPANY_RE = re.compile(r'<span class="company-name[^"]*">(.*?)</span>', re.DOTALL)
_TITLE_RE = re.compile(r'<h6 class="job-title[^"]*"[^>]*>(.*?)</h6>', re.DOTALL)
_DATE_RE = re.compile(r'<span class="date[^"]*">(.*?)</span>', re.DOTALL)
_SKILL_RE = re.compile(r'<img[^>]*\btitle="([^"]*)"')
_HYBRID_SUFFIX_RE = re.compile(r'<span class="suffix-hybrid">(.*?)</span>', re.DOTALL)
_HIDDEN_TEXT_RE = re.compile(r'<span class="hidden-text">.*?</span>', re.DOTALL)
_TOOLTIP_RE = re.compile(r'<div class="badge-tooltip[^"]*">.*?</div>', re.DOTALL)
_PIN_ALT_RE = re.compile(r'<img[^>]*\balt="([^"]*)"')
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

# Bulgarian month abbreviations as rendered on listing cards ("17 дек.").
_MONTHS = {
    "яну": 1, "фев": 2, "мар": 3, "апр": 4, "май": 5, "юни": 6,
    "юли": 7, "авг": 8, "сеп": 9, "окт": 10, "ное": 11, "дек": 12,
}
_LISTING_DATE_RE = re.compile(r"^(\d{1,2})\s*([а-я]+\.)$")

# Detail-page structures.
_DETAIL_TITLE_RE = re.compile(r'<h1 class="job-title[^"]*"[^>]*>(.*?)</h1>', re.DOTALL)
_DETAIL_COMPANY_RE = re.compile(r'<span class="company-name[^"]*">(.*?)</span>', re.DOTALL)
_DETAIL_DATE_RE = re.compile(r'<li class="date-posted">.*?datetime="([^"]+)"', re.DOTALL)
_DETAIL_DESC_RE = re.compile(
    r'<div class="job_description">(.*?)<div class="apply-button-wrap">', re.DOTALL
)

_EMPTY_STATE_RE = re.compile(r'Няма резултати')


def _clean(fragment: str) -> str:
    """Strip tags, decode entities, and collapse whitespace."""
    text = _TAG_RE.sub(" ", fragment)
    text = html_lib.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def parse_listing(html: str) -> list[dict[str, Any]]:
    """Parse job cards from a dev.bg search-result page.

    Returns a list of partial job dicts (source_id, title, company, url,
    slug, location, contract, salary_text, work_format, regions, skills,
    posted_text, posted_at, description). Cards that cannot be parsed are
    skipped; an empty list means "no results on this page" (including the
    "Няма резултати" empty state).
    """
    if _EMPTY_STATE_RE.search(html):
        return []

    jobs: list[dict[str, Any]] = []
    for match in _CARD_RE.finditer(html):
        job_id, card = match.group(1), match.group(2)
        job = _parse_card(job_id, card)
        if job is None:
            print(f"WARNING: could not parse a dev.bg listing card {job_id}; skipping", flush=True)
            continue
        jobs.append(job)
    return jobs


def _parse_card(job_id: str, card: str) -> dict[str, Any] | None:
    """Parse a single listing card; return None when it lacks a job link."""
    link = _JOB_LINK_RE.search(card)
    if not link:
        return None
    slug = link.group(1)

    title_match = _TITLE_RE.search(card)
    title = _clean(title_match.group(1)) if title_match else ""
    if not title:
        return None

    company_match = _COMPANY_RE.search(card)
    company = _clean(company_match.group(1)) if company_match else ""

    date_match = _DATE_RE.search(card)
    posted_text = _clean(date_match.group(1)) if date_match else ""

    skills: list[str] = []
    for raw in _SKILL_RE.findall(card):
        skill = _clean(raw)
        if skill and skill not in skills:
            skills.append(skill)

    location, work_format, salary_text = _parse_badges(card)

    return {
        "source_id": job_id,
        "title": title,
        "company": company,
        "url": f"https://dev.bg/company/jobads/{slug}/",
        "slug": slug,
        "location": location,
        "contract": "",
        "salary_text": salary_text,
        "work_format": work_format,
        "regions": [],
        "skills": skills,
        "posted_text": posted_text,
        "posted_at": None,
        "description": "",
    }


def _iter_badge_spans(card: str):
    """Yield (classes, body) for each top-level badge span in a card.

    Badge bodies contain nested ``<span>`` elements (hidden-text,
    tooltip-title, tooltip text), so a lazy ``.*?</span>`` match would
    stop at the first nested close. This scanner tracks span nesting
    depth and yields only complete top-level badge spans.
    """
    for m in re.finditer(r'<span class="\s*(badge[^"]*)"[^>]*>', card):
        depth = 1
        pos = m.end()
        while pos < len(card) and depth > 0:
            nxt_open = card.find("<span", pos)
            nxt_close = card.find("</span>", pos)
            if nxt_close == -1:
                break
            if nxt_open != -1 and nxt_open < nxt_close:
                depth += 1
                pos = nxt_open + 5
            else:
                depth -= 1
                pos = nxt_close + 7
        if depth == 0:
            yield m.group(1), card[m.end():pos - 7]


def _parse_badges(card: str) -> tuple[str, str, str]:
    """Extract (location, work_format, salary_text) from a card's badges.

    Badge variants on search pages:
    - office: ``badge`` / ``badge no-padding`` — pin icon (alt=city) +
      city text
    - hybrid: ``badge hybrid has-tooltip has-hidden-text`` — city text
      plus a ``suffix-hybrid`` span ("Hybrid") and a tooltip that must
      be excluded
    - remote: ``badge green bold remote`` — "Fully Remote"
    - salary: ``badge blue ...`` — e.g. "3 000 - 6 000 €" plus hidden
      "Нетна заплата" text and a tooltip that must be excluded
    """
    location = ""
    work_format = ""
    salary_text = ""
    for classes, body in _iter_badge_spans(card):
        cls = classes.casefold()
        # Tooltip/hidden text is not part of the badge value.
        body = _HIDDEN_TEXT_RE.sub(" ", _TOOLTIP_RE.sub(" ", body))
        text = _clean(body)
        alt = _PIN_ALT_RE.search(body)
        alt_text = _clean(alt.group(1)) if alt else ""
        if "hybrid" in cls:
            work_format = "hybrid"
            # The city is the text outside the suffix-hybrid span; when
            # the badge has no text, fall back to the pin icon's alt.
            hybrid = _HYBRID_SUFFIX_RE.search(body)
            if hybrid:
                text = _clean(_HYBRID_SUFFIX_RE.sub(" ", body))
            if not text:
                text = alt_text
            if text:
                location = text
        elif "remote" in cls:
            work_format = "remote"
        elif "blue" in cls:
            salary_text = text
        elif text and not location:
            location = text
        elif alt_text and not location:
            # Office badge whose city is only in the pin icon's alt text.
            location = alt_text
    return location, work_format, salary_text


def parse_listing_date(text: str, now: datetime) -> str | None:
    """Convert a year-less listing date ("17 дек.") to an ISO date.

    The site omits the year on listing cards, so the year is inferred as
    the most recent occurrence of that (month, day) at or before today's
    calendar date (handles the year-boundary wrap: a "28 дек." card seen
    on 2 яну is dated to the previous December). "Today" is compared on
    the calendar date alone, so a card posted earlier the same day is not
    pushed into the previous year by timezone drift. Returns None when the
    text cannot be interpreted.
    """
    match = _LISTING_DATE_RE.match((text or "").strip())
    if not text or not match:
        return None
    day = int(match.group(1))
    month = _MONTHS.get(match.group(2)[:-1])  # strip trailing "."
    if month is None or not 1 <= day <= 31:
        return None
    today = now.date()
    try:
        candidate = datetime(now.year, month, day, tzinfo=timezone.utc)
    except ValueError:
        return None
    if candidate.date() > today:
        try:
            candidate = datetime(now.year - 1, month, day, tzinfo=timezone.utc)
        except ValueError:
            return None
    return candidate.isoformat()


def parse_listing_age_days(text: str, now: datetime) -> float | None:
    """Age in days of a year-less listing date, for crawl stop decisions.

    Resolves the date against ``now`` (same calendar-date semantics as
    :func:`parse_listing_date`) and returns ``floor((now - date).days)``,
    i.e. 0 for a card posted earlier the same calendar day. Returns None
    when the text cannot be interpreted (never treated as stale by the
    crawl stop; the deterministic evaluate() pass rejects unparseable
    dates as posting_date_unknown).
    """
    iso = parse_listing_date(text, now)
    if not iso:
        return None
    posted = datetime.fromisoformat(iso)
    return float((now - posted).days)


def parse_detail(html: str) -> dict[str, Any]:
    """Parse exact metadata from a dev.bg job detail page.

    Returns partial fields: title, company, posted_at (ISO date at 00:00
    UTC, or None), description (full text), skills, location,
    work_format. Missing fields are omitted/None.

    The main job's own markup (title/company/description/tech-stack/meta
    list) is parsed; the related-jobs sidebar (badges-wrap blocks with
    job-card-badge divs) is never touched.
    """
    result: dict[str, Any] = {}

    title_match = _DETAIL_TITLE_RE.search(html)
    if title_match:
        result["title"] = _clean(title_match.group(1))
    company_match = _DETAIL_COMPANY_RE.search(html)
    if company_match:
        result["company"] = _clean(company_match.group(1))

    date_match = _DETAIL_DATE_RE.search(html)
    if date_match:
        try:
            dt = datetime.strptime(date_match.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
            result["posted_at"] = dt.isoformat()
        except ValueError:
            pass

    desc_match = _DETAIL_DESC_RE.search(html)
    if desc_match:
        text = _clean(desc_match.group(1))
        if text:
            result["description"] = text

    # Tech-stack images live inside the <div class="tech-stack"> section,
    # which immediately precedes the job description; scan that window
    # (other title= images on the page are logos/related-job cards).
    i_ts = html.find('<div class="tech-stack">')
    if i_ts != -1:
        i_desc = html.find('<div class="job_description">', i_ts)
        ts_end = i_desc if i_desc != -1 else len(html)
        skills: list[str] = []
        for raw in _SKILL_RE.findall(html[i_ts:ts_end]):
            skill = _clean(raw)
            if skill and skill not in skills:
                skills.append(skill)
        if skills:
            result["skills"] = skills

    # The main job card's own badges (tags-wrap between the title and the
    # description): office/hybrid city badge, remote badge, salary badge.
    # The related-jobs sidebar (badges-wrap / job-card-badge blocks later
    # in the page) is never matched because the scan stops at the
    # description.
    badge_region = html
    desc_end = html.find('<div class="apply-button-wrap">')
    if desc_end != -1:
        badge_region = html[:desc_end]
    for classes, body in _iter_badge_spans(badge_region):
        cls = classes.casefold()
        body = _HIDDEN_TEXT_RE.sub(" ", _TOOLTIP_RE.sub(" ", body))
        text = _clean(body)
        if "remote" in cls:
            result["work_format"] = "remote"
        elif "hybrid" in cls:
            result["work_format"] = "hybrid"
            hybrid = _HYBRID_SUFFIX_RE.search(body)
            if hybrid:
                text = _clean(_HYBRID_SUFFIX_RE.sub(" ", body))
            if text and not result.get("location"):
                result["location"] = text
        elif "blue" in cls:
            if text and not result.get("salary_text"):
                result["salary_text"] = text
        elif text and not result.get("location"):
            result["location"] = text

    return result