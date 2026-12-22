"""Unit tests for the jsgurujobs.com collector.

Covers the site-specific pieces that must stay in sync with the real
jsgurujobs.com pages (verified by manual exploration):

- ``fetcher``: URL building + paginator-total parsing
- ``parser``: listing-card parsing, relative-date conversion, detail-page
  parsing (fixture HTML mirrors the server-rendered site markup)
- ``filters``: keyword gate semantics (site search includes skills) and
  the delegation to the shared deterministic evaluate()
- ``collector``: card normalization, detail-fetch decisions, stale-date
  estimation, pagination stop conditions, and a full end-to-end
  ``run_pipeline()`` against a temporary repo root with a stubbed
  ``fetch_text`` (no network access).
"""
from __future__ import annotations

import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from jobhunter.collectors.jsgurujobs import collector
from jobhunter.collectors.jsgurujobs.collector import (
    NAME,
    _estimate_posted_at,
    _is_too_old,
    _needs_detail_fetch,
    _normalize_job,
    _resolve_posted_date,
    _crawl_keyword,
    run_pipeline,
    run,
)
from jobhunter.collectors.jsgurujobs.fetcher import (
    build_detail_url,
    build_listing_url,
    build_search_url,
    parse_total_results,
)
from jobhunter.collectors.jsgurujobs.filters import (
    evaluate_jsgurujobs,
    keyword_matches,
)
from jobhunter.collectors.jsgurujobs.parser import (
    parse_detail,
    parse_listing,
    parse_relative_age_days,
)

NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# HTML fixtures mirroring the real site markup (see parser.py docstring).
# ---------------------------------------------------------------------------

def _card(job_id: str, title: str = "Senior Angular Developer",
          company: str = "Acme Corp", location: str = "Poland (Remote)",
          contract: str = "Full-time", salary: str = "up to 35,000 PLN",
          badges: str = '<span class="rounded text-xs font-medium bg-blue-100 text-blue-800">🌍 Remote</span><span class="rounded text-xs font-medium bg-green-100 text-green-800">Worldwide</span>',
          skills: str = '<span class="rounded-full text-xs font-medium bg-gray-100 text-gray-800"> Angular </span><span class="rounded-full text-xs font-medium bg-gray-100 text-gray-800"> TypeScript </span>',
          posted_text: str = "5 hours ago",
          description: str = "Build angular frontends for our platform.") -> str:
    return f'''<div class="p-4 sm:p-6 min-w-0 bg-white">
<div class="flex items-start gap-4">
<div class="min-w-0 flex-1">
<h3 class="text-lg font-semibold text-gray-900">
<a href="https://jsgurujobs.com/jobs/{job_id}" class="hover:text-blue-600">{title}</a>
</h3>
<p class="mt-1 text-sm text-gray-500 break-words">{company}</p>
<div class="mt-2 flex flex-wrap gap-x-4 gap-y-1 items-center text-sm text-gray-500"><span>{location}</span><span>{contract}</span><span>{salary}</span></div>
<div class="mt-2 flex flex-wrap gap-2">{badges}</div>
<div class="mt-2 flex flex-wrap gap-1">{skills}</div>
<p class="mt-1 text-xs text-gray-400"><span class="text-xs text-gray-400">{posted_text}</span></p>
<div class="mt-4 text-sm text-gray-600 break-words sm:ml-16">{description}</div>
</div>
</div>
</div>'''


def _paginator(total: int, first: int = 1, last: int = 10) -> str:
    return f'<div class="mt-4 text-sm text-gray-700">Showing <span class="font-medium">{first}</span> to <span class="font-medium">{last}</span> of <span class="font-medium">{total}</span> results</div>'


def _listing(cards: list[str], total: int | None = None) -> str:
    parts = ["<main class=\"mx-auto max-w-4xl px-4 py-8\">"]
    parts.extend(cards)
    if total is not None:
        parts.append(_paginator(total))
    parts.append("</main>")
    return "\n".join(parts)


def _detail(job_id: str = "796", title: str = "Senior Angular Developer",
            company: str = "Acme Corp", location: str = "Poland (Remote)",
            job_type: str = "Full-time", work_format: str = "🌍 Remote Worldwide",
            salary: str = "up to 35,000 PLN",
            posted: str = "December 20, 2026",
            description: str = "Full job description for the role.") -> str:
    return f'''<main class="mx-auto max-w-4xl px-4 py-8">
<h1 class="text-2xl font-bold text-gray-900">{title}</h1>
<p class="mt-1 text-lg text-gray-500 break-words">{company}</p>
<dl class="mt-6 space-y-4">
<div><dt class="text-sm font-medium text-gray-500">Location</dt><dd class="mt-1 text-gray-900">{location}</dd></div>
<div><dt class="text-sm font-medium text-gray-500">Job Type</dt><dd class="mt-1 text-gray-900">{job_type}</dd></div>
<div><dt class="text-sm font-medium text-gray-500">Work Format</dt><dd class="mt-1 text-gray-900"><span class="rounded text-xs font-medium bg-blue-100 text-blue-800">🌍 Remote</span> <span class="rounded text-xs font-medium bg-green-100 text-green-800">Worldwide</span></dd></div>
<div><dt class="text-sm font-medium text-gray-500">Salary</dt><dd class="mt-1 text-gray-900">{salary}</dd></div>
<div><dt class="text-sm font-medium text-gray-500">Posted</dt><dd class="mt-1 text-gray-900">{posted}</dd></div>
</dl>
<div class="mt-8 rounded-lg border border-gray-200 bg-white shadow-sm">
<div class="px-4 py-5 sm:p-6 prose prose-sm max-w-none text-gray-700"><p>{description}</p></div>
</div>
</main>'''


# ---------------------------------------------------------------------------
# fetcher.py — URL building and paginator parsing
# ---------------------------------------------------------------------------

class TestFetcher(unittest.TestCase):
    def test_build_listing_url_omits_empty_params(self):
        self.assertEqual(
            build_listing_url({"search": "", "page": "", "country": "pl"}),
            "https://jsgurujobs.com/jobs?country=pl",
        )
        self.assertEqual(
            build_listing_url({}),
            "https://jsgurujobs.com/jobs",
        )

    def test_build_search_url_defaults(self):
        self.assertEqual(
            build_search_url("angular"),
            "https://jsgurujobs.com/jobs?search=angular&work_mode=remote&remote_region=worldwide",
        )

    def test_build_search_url_page_one_omits_page_param(self):
        url = build_search_url("react", page=1)
        self.assertNotIn("page=", url)

    def test_build_search_url_pagination(self):
        url = build_search_url("react", work_mode="remote", remote_region="worldwide", page=3)
        self.assertIn("search=react", url)
        self.assertIn("page=3", url)

    def test_build_detail_url(self):
        self.assertEqual(build_detail_url("796"), "https://jsgurujobs.com/jobs/796")

    def test_parse_total_results_plain(self):
        html = "Showing 1 to 10 of 62 results"
        self.assertEqual(parse_total_results(html), 62)

    def test_parse_total_results_with_markup(self):
        html = _paginator(62)
        self.assertEqual(parse_total_results(html), 62)

    def test_parse_total_results_missing_returns_none(self):
        self.assertIsNone(parse_total_results("No jobs found"))


# ---------------------------------------------------------------------------
# parser.py — listing cards, relative dates, detail pages
# ---------------------------------------------------------------------------

class TestParseListing(unittest.TestCase):
    def test_parse_card_fields(self):
        jobs = parse_listing(_listing([_card("796")]))
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job["source_id"], "796")
        self.assertEqual(job["title"], "Senior Angular Developer")
        self.assertEqual(job["company"], "Acme Corp")
        self.assertEqual(job["url"], "https://jsgurujobs.com/jobs/796")
        self.assertEqual(job["location"], "Poland (Remote)")
        self.assertEqual(job["contract"], "Full-time")
        self.assertEqual(job["salary_text"], "up to 35,000 PLN")
        self.assertEqual(job["work_format"], "remote")
        self.assertEqual(job["regions"], ["Worldwide"])
        self.assertEqual(job["skills"], ["Angular", "TypeScript"])
        self.assertEqual(job["posted_text"], "5 hours ago")
        self.assertIn("angular frontends", job["description"])
        self.assertIsNone(job["posted_at"])

    def test_parse_multiple_cards(self):
        html = _listing([_card("1", title="First"), _card("2", title="Second")])
        jobs = parse_listing(html)
        self.assertEqual([j["source_id"] for j in jobs], ["1", "2"])
        self.assertEqual([j["title"] for j in jobs], ["First", "Second"])

    def test_empty_state_returns_no_jobs(self):
        self.assertEqual(parse_listing("<main>No jobs found</main>"), [])

    def test_missing_job_link_card_is_skipped(self):
        # A card without a job link is malformed: skipped, not fatal.
        broken = '<div class="p-4 sm:p-6 min-w-0 bg-white"><p>no link here</p></div>'
        with mock.patch.object(collector, "parse_listing", wraps=parse_listing):
            jobs = parse_listing(_listing([broken, _card("5")]))
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["source_id"], "5")

    def test_html_entities_are_decoded(self):
        html = _listing([_card("9", title="Dev &amp; Designer")])
        jobs = parse_listing(html)
        self.assertEqual(jobs[0]["title"], "Dev & Designer")


class TestParseRelativeAge(unittest.TestCase):
    def test_hours(self):
        self.assertAlmostEqual(parse_relative_age_days("5 hours ago", NOW), 5 / 24)
        self.assertAlmostEqual(parse_relative_age_days("1 hour ago", NOW), 1 / 24)

    def test_days_weeks_months_years(self):
        self.assertEqual(parse_relative_age_days("4 days ago", NOW), 4.0)
        self.assertEqual(parse_relative_age_days("1 week ago", NOW), 7.0)
        self.assertEqual(parse_relative_age_days("2 months ago", NOW), 60.0)
        self.assertEqual(parse_relative_age_days("1 year ago", NOW), 365.0)

    def test_just_now_variants(self):
        self.assertEqual(parse_relative_age_days("Just posted", NOW), 0.0)
        self.assertEqual(parse_relative_age_days("just now", NOW), 0.0)
        self.assertEqual(parse_relative_age_days("Today", NOW), 0.0)

    def test_minutes_seconds(self):
        self.assertAlmostEqual(parse_relative_age_days("30 minutes ago", NOW), 30 / 1440)
        self.assertAlmostEqual(parse_relative_age_days("90 seconds ago", NOW), 90 / 86400)

    def test_unparseable_returns_none(self):
        self.assertIsNone(parse_relative_age_days("", NOW))
        self.assertIsNone(parse_relative_age_days("yesterday-ish", NOW))
        self.assertIsNone(parse_relative_age_days("December 20, 2026", NOW))


class TestParseDetail(unittest.TestCase):
    def test_parse_detail_fields(self):
        detail = parse_detail(_detail())
        self.assertEqual(detail["title"], "Senior Angular Developer")
        self.assertEqual(detail["company"], "Acme Corp")
        self.assertEqual(detail["location"], "Poland (Remote)")
        self.assertEqual(detail["contract"], "Full-time")
        self.assertEqual(detail["salary_text"], "up to 35,000 PLN")
        self.assertEqual(detail["work_format"], "remote")
        self.assertEqual(detail["regions"], ["Worldwide"])
        self.assertEqual(detail["posted_at"], "2026-12-20T00:00:00+00:00")
        self.assertIn("Full job description", detail["description"])

    def test_unspecified_salary_is_dropped(self):
        detail = parse_detail(_detail(salary="Not specified"))
        self.assertNotIn("salary_text", detail)

    def test_unparseable_posted_date_is_dropped(self):
        detail = parse_detail(_detail(posted="sometime soon"))
        self.assertNotIn("posted_at", detail)

    def test_missing_fields_are_omitted(self):
        detail = parse_detail("<main><h1>Only a title</h1></main>")
        self.assertEqual(detail, {"title": "Only a title"})


# ---------------------------------------------------------------------------
# filters.py — keyword gate + shared-evaluate delegation
# ---------------------------------------------------------------------------

def _job(**overrides):
    job = {
        "source": NAME,
        "source_id": "1",
        "title": "Senior Angular Developer",
        "company": "Acme Corp",
        "url": "https://jsgurujobs.com/jobs/1",
        "location": "Poland (Remote)",
        "regions": ["Worldwide"],
        "category": None,
        "contract": "Full-time",
        "salary_text": "up to 35,000 PLN",
        "salary_value": None,
        "seniority": None,
        "work_format": "remote",
        "skills": ["Angular", "TypeScript"],
        "posted_text": "5 hours ago",
        "posted_at": "2026-12-21T00:00:00+00:00",
    }
    job.update(overrides)
    return job


class TestKeywordMatches(unittest.TestCase):
    def test_title_match(self):
        self.assertTrue(keyword_matches(_job(), ["angular"]))

    def test_company_match_case_insensitive(self):
        self.assertTrue(keyword_matches(_job(), ["ACME"]))

    def test_skills_match_wins_over_shared_evaluate(self):
        # Site search covers skills; the shared evaluate() (title+company
        # only) must not reject a skills-only match.
        job = _job(title="Backend Engineer", company="OtherCo", skills=["React Native"])
        self.assertTrue(keyword_matches(job, ["react"]))
        cfg = {"include_keywords": ["react"], "posted_within_days": 2}
        self.assertEqual(evaluate_jsgurujobs(job, cfg, NOW), [])

    def test_no_match(self):
        self.assertFalse(keyword_matches(_job(), ["django"]))

    def test_empty_keyword_list_matches_nothing(self):
        self.assertFalse(keyword_matches(_job(), []))


class TestEvaluateJsgurujobs(unittest.TestCase):
    def test_no_include_keyword_match(self):
        job = _job(title="Backend Engineer", company="OtherCo", skills=[])
        cfg = {"include_keywords": ["angular"]}
        self.assertEqual(evaluate_jsgurujobs(job, cfg, NOW), ["no_include_keyword_match"])

    def test_empty_include_keywords_skips_gate(self):
        job = _job(title="Backend Engineer", company="OtherCo", skills=[])
        self.assertEqual(evaluate_jsgurujobs(job, {"include_keywords": []}, NOW), [])

    def test_delegates_shared_reasons(self):
        job = _job(contract="Part-time")
        cfg = {"contract_types": ["Full-time"]}
        self.assertIn("contract_not_allowed", evaluate_jsgurujobs(job, cfg, NOW))

    def test_location_and_region_filters(self):
        job = _job(location="Germany (Remote)", regions=["Europe"])
        cfg = {"locations": ["Poland"]}
        self.assertIn("location_not_allowed", evaluate_jsgurujobs(job, cfg, NOW))

    def test_unknown_salary_rejected_when_minimum_set(self):
        cfg = {"minimum_salary_value": 50000}
        self.assertIn("salary_below_minimum_or_unknown",
                      evaluate_jsgurujobs(_job(), cfg, NOW))

    def test_posted_within_days_window(self):
        job = _job(posted_at="2026-12-10T00:00:00+00:00")
        cfg = {"posted_within_days": 2}
        self.assertIn("outside_posting_age_window", evaluate_jsgurujobs(job, cfg, NOW))

    def test_unknown_posted_date(self):
        job = _job(posted_at=None)
        cfg = {"posted_within_days": 2}
        self.assertIn("posting_date_unknown", evaluate_jsgurujobs(job, cfg, NOW))


# ---------------------------------------------------------------------------
# collector.py — normalization, date resolution, crawl helpers
# ---------------------------------------------------------------------------

class TestCollectorHelpers(unittest.TestCase):
    def test_normalize_job_maps_shared_schema(self):
        card = parse_listing(_listing([_card("796")]))[0]
        job = _normalize_job(card)
        self.assertEqual(job["source"], NAME)
        self.assertEqual(job["source_id"], "796")
        self.assertEqual(job["url"], "https://jsgurujobs.com/jobs/796")
        self.assertIsNone(job["category"])
        self.assertIsNone(job["salary_value"])
        self.assertIsNone(job["seniority"])
        self.assertEqual(job["posted_text"], "5 hours ago")
        self.assertIs(job["raw"], card)

    def test_needs_detail_fetch_for_fresh_relative_dates(self):
        self.assertTrue(_needs_detail_fetch(_job(posted_at=None, posted_text="5 hours ago")))
        self.assertTrue(_needs_detail_fetch(_job(posted_at=None, posted_text="Just posted")))

    def test_needs_detail_fetch_for_unparseable_date(self):
        self.assertTrue(_needs_detail_fetch(_job(posted_at=None, posted_text="??")))
        self.assertTrue(_needs_detail_fetch(_job(posted_at=None, posted_text="")))

    def test_needs_no_fetch_for_stale_dates(self):
        self.assertFalse(_needs_detail_fetch(_job(posted_at=None, posted_text="4 days ago")))

    def test_needs_no_fetch_when_posted_at_already_set(self):
        self.assertFalse(_needs_detail_fetch(_job(posted_text="5 hours ago")))

    def test_estimate_posted_at_floors_to_midnight(self):
        job = _job(posted_at=None, posted_text="2 days ago")
        estimated = _estimate_posted_at(job, NOW)
        self.assertEqual(estimated, "2026-12-19T00:00:00+00:00")

    def test_estimate_posted_at_unparseable_returns_none(self):
        self.assertIsNone(_estimate_posted_at(_job(posted_text="??"), NOW))

    def test_is_too_old(self):
        cfg = {"posted_within_days": 2}
        self.assertTrue(_is_too_old({"posted_text": "5 days ago"}, NOW, cfg))
        self.assertFalse(_is_too_old({"posted_text": "1 day ago"}, NOW, cfg))
        # Unparseable/missing dates are never "too old" (evaluate() rejects
        # them as posting_date_unknown instead).
        self.assertFalse(_is_too_old({"posted_text": "???"}, NOW, cfg))
        self.assertFalse(_is_too_old({"posted_text": ""}, NOW, cfg))
        # No window configured: never stale.
        self.assertFalse(_is_too_old({"posted_text": "90 days ago"}, NOW, {}))

    def test_resolve_posted_date_fills_fields(self):
        job = _job(posted_at=None, source_id="796", location="", contract="",
                   salary_text="", description="", work_format="")
        detail_html = _detail()
        with mock.patch.object(collector, "fetch_text", return_value=detail_html) as fetch:
            _resolve_posted_date(job)
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[0], "https://jsgurujobs.com/jobs/796")
        self.assertEqual(job["posted_at"], "2026-12-20T00:00:00+00:00")
        self.assertEqual(job["location"], "Poland (Remote)")
        self.assertEqual(job["contract"], "Full-time")
        self.assertIn("Full job description", job["description"])

    def test_resolve_posted_date_keeps_card_values_on_fetch_failure(self):
        job = _job(posted_at=None, source_id="796", location="Card location")
        with mock.patch.object(collector, "fetch_text",
                               side_effect=OSError("network down")):
            with redirect_stderr(io.StringIO()):
                _resolve_posted_date(job)
        self.assertIsNone(job["posted_at"])
        self.assertEqual(job["location"], "Card location")  # unchanged

    def test_resolve_posted_date_skips_when_no_source_id(self):
        job = _job(posted_at=None, source_id=None)
        with mock.patch.object(collector, "fetch_text") as fetch:
            _resolve_posted_date(job)
        fetch.assert_not_called()


class TestCrawlKeyword(unittest.TestCase):
    """Pagination + stop conditions for one keyword search."""

    def setUp(self):
        self.cfg = {"posted_within_days": 2}
        self.pages = {}  # page number -> html
        self.calls = []

        def fake_fetch(url, **kwargs):
            self.calls.append(url)
            if "page=" in url:
                page = int(url.split("page=")[1])
                return self.pages[page]
            return self.pages[1]

        self.fetch_patch = mock.patch.object(collector, "fetch_text", side_effect=fake_fetch)
        self.fetch_patch.start()
        self.addCleanup(self.fetch_patch.stop)

    def test_single_page_crawl_stops_at_last_page(self):
        self.pages[1] = _listing([_card("1")], total=1)
        cards = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual(len(cards), 1)
        self.assertEqual(len(self.calls), 1)

    def test_pagination_follows_paginator_total(self):
        # 12 results => 2 pages (10 per page); the crawl must fetch both.
        self.pages[1] = _listing([_card("1"), _card("2", posted_text="1 day ago")], total=12)
        self.pages[2] = _listing([_card("3", posted_text="1 day ago")], total=12)
        cards = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([c["source_id"] for c in cards], ["1", "2", "3"])
        self.assertEqual(len(self.calls), 2)

    def test_pagination_stops_at_stale_card(self):
        # Newest-first: page 2 has a card older than the 2-day window, so
        # the crawl must stop without fetching page 3.
        self.pages[1] = _listing([_card("1", posted_text="1 day ago")], total=12)
        self.pages[2] = _listing([_card("2", posted_text="5 days ago")], total=12)
        self.pages[3] = _listing([_card("3", posted_text="1 day ago")], total=12)
        cards = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([c["source_id"] for c in cards], ["1", "2"])
        self.assertEqual(len(self.calls), 2)  # page 3 never fetched

    def test_empty_page_ends_crawl(self):
        # 12 results => page 2 exists but renders the empty state.
        self.pages[1] = _listing([_card("1")], total=12)
        self.pages[2] = _listing([], total=12)
        cards = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([c["source_id"] for c in cards], ["1"])

    def test_first_page_fetch_error_propagates(self):
        from jobhunter.common.http import FetchError
        with mock.patch.object(collector, "fetch_text",
                               side_effect=FetchError("boom", url="u", kind="network")):
            with self.assertRaises(FetchError):
                _crawl_keyword("angular", NOW, self.cfg)

    def test_later_page_fetch_error_ends_crawl_gracefully(self):
        from jobhunter.common.http import FetchError
        self.pages[1] = _listing([_card("1", posted_text="1 day ago")], total=12)
        calls = []

        def fetch(url, **kwargs):
            calls.append(url)
            if "page=2" in url:
                raise FetchError("boom", url=url, kind="network")
            return self.pages[1]

        with mock.patch.object(collector, "fetch_text", side_effect=fetch):
            with redirect_stderr(io.StringIO()):
                cards = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([c["source_id"] for c in cards], ["1"])
        self.assertEqual(len(calls), 2)

    def test_unknown_total_uses_stale_card_stop(self):
        # No paginator total: pagination must not run to MAX_PAGES; the
        # stale-card condition ends the crawl.
        self.pages[1] = _listing([_card("1", posted_text="1 day ago")])
        self.pages[2] = _listing([_card("2", posted_text="9 days ago")])
        cards = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([c["source_id"] for c in cards], ["1", "2"])
        self.assertEqual(len(self.calls), 2)


# ---------------------------------------------------------------------------
# collector.run_pipeline — end-to-end against a temp repo root
# ---------------------------------------------------------------------------

class TestRunPipeline(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "config").mkdir()
        self.cfg = {
            "include_keywords": ["angular"],
            "exclude_keywords": [],
            "locations": ["Remote", "Poland"],
            "regions": ["Worldwide"],
            "categories": [],
            "contract_types": [],
            "seniority": [],
            "minimum_salary_value": None,
            "exclude_companies": [],
            "posted_within_days": 2,
        }
        (self.root / "config" / "filters.json").write_text(
            json.dumps(self.cfg), encoding="utf-8"
        )
        # Route root resolution to the temp root.
        self.env_patch = mock.patch.dict(
            "os.environ", {"JOB_HUNTER_ROOT": str(self.root)}
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        self.stdout = io.StringIO()
        self.stderr = io.StringIO()
        out_patch = redirect_stdout(self.stdout)
        err_patch = redirect_stderr(self.stderr)
        out_patch.__enter__()
        err_patch.__enter__()
        self.addCleanup(out_patch.__exit__, None, None, None)
        self.addCleanup(err_patch.__exit__, None, None, None)

    def _run(self, pages: dict[int, str], detail_html: str | None = None):
        """Run run_pipeline with fetch_text stubbed from ``pages``.

        The pipeline clock is pinned to the test's fixed ``NOW`` so the
        fixtures' relative/posted dates stay deterministic (the suite must
        not depend on the real system date).
        """
        calls = []

        def fake_fetch(url, **kwargs):
            calls.append(url)
            if "/jobs/" in url and "page=" not in url:
                if detail_html is not None:
                    return detail_html
                return _listing([])  # detail without date metadata
            for page, html in pages.items():
                if page == 1 and "page=" not in url:
                    return html
                if f"page={page}" in url:
                    return html
            raise AssertionError(f"unexpected fetch: {url}")

        with mock.patch.object(collector, "fetch_text", side_effect=fake_fetch):
            return run_pipeline(now=NOW), calls

    def _read(self, rel: str):
        return json.loads((self.root / rel).read_text(encoding="utf-8"))

    def test_success_writes_all_exports_and_updates_db(self):
        card = _card("796", posted_text="5 hours ago")
        pages = {1: _listing([card], total=1)}
        detail = _detail(posted="December 20, 2026")

        code, calls = self._run(pages, detail_html=detail)
        self.assertEqual(code, 0, self.stderr.getvalue())

        # Listing fetched once; detail fetched once (fresh relative date).
        self.assertEqual(len(calls), 2)
        self.assertIn("search=angular", calls[0])
        self.assertEqual(calls[1], "https://jsgurujobs.com/jobs/796")

        # Raw snapshot.
        snapshot = self._read("data/raw/jsgurujobs/latest.json")
        self.assertEqual(snapshot["source"], NAME)
        self.assertEqual(snapshot["count"], 1)
        self.assertEqual(snapshot["jobs"][0]["source_id"], "796")
        self.assertEqual(snapshot["jobs"][0]["posted_at"], "2026-12-20T00:00:00+00:00")

        # Keyword matches export.
        kw = self._read("data/processed/keyword_matches.json")
        self.assertEqual(kw["count"], 1)
        self.assertEqual(kw["jobs"][0]["source_id"], "796")

        # Shortlist: job passes all filters (remote, worldwide, angular, fresh).
        shortlist = self._read("data/processed/shortlist.json")
        self.assertEqual(shortlist["count"], 1)
        self.assertEqual(shortlist["jobs"][0]["source_id"], "796")
        self.assertEqual(self._read("data/processed/rejected_jobs.json")["count"], 0)

        # SQLite storage updated.
        db = sqlite3.connect(self.root / "data" / "jobs.sqlite3")
        try:
            rows = db.execute("SELECT source, source_id, passed_filters FROM jobs").fetchall()
        finally:
            db.close()
        self.assertEqual(rows, [("jsgurujobs", "796", 1)])

        # all_jobs.json export.
        self.assertEqual(self._read("data/processed/all_jobs.json")["count"], 1)

    def test_stale_job_is_rejected_without_detail_fetch(self):
        # "5 days ago" is unambiguously outside the 2-day window: no detail
        # fetch, and the rejection reason comes from the estimated date.
        card = _card("797", posted_text="5 days ago")
        pages = {1: _listing([card], total=1)}
        code, calls = self._run(pages)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(len(calls), 1)  # no detail fetch

        rejected = self._read("data/processed/rejected_jobs.json")
        self.assertEqual(rejected["count"], 1)
        self.assertIn("outside_posting_age_window",
                      rejected["jobs"][0]["_rejection_reasons"])
        self.assertEqual(self._read("data/processed/shortlist.json")["count"], 0)

    def test_no_keywords_configured_treats_all_as_matches(self):
        self.cfg["include_keywords"] = []
        (self.root / "config" / "filters.json").write_text(
            json.dumps(self.cfg), encoding="utf-8"
        )
        card = _card("798")
        pages = {1: _listing([card], total=1)}
        code, _ = self._run(pages, detail_html=_detail())
        self.assertEqual(code, 0, self.stderr.getvalue())
        kw = self._read("data/processed/keyword_matches.json")
        self.assertEqual(kw["count"], 1)

    def test_all_fetch_failures_preserve_outputs_and_exit_1(self):
        from jobhunter.common.http import FetchError
        with mock.patch.object(collector, "fetch_text",
                               side_effect=FetchError("boom", url="u", kind="network")):
            code = run_pipeline()
        self.assertEqual(code, 1)
        self.assertIn("preserving previous outputs", self.stderr.getvalue())
        # Nothing written.
        self.assertFalse((self.root / "data" / "raw" / "jsgurujobs" / "latest.json").exists())
        self.assertFalse((self.root / "data" / "jobs.sqlite3").exists())

    def test_no_jobs_collected_exits_1_with_warning(self):
        pages = {1: _listing([], total=0)}
        code, _ = self._run(pages)
        self.assertEqual(code, 1)
        self.assertIn("No jobs found for configured keywords", self.stderr.getvalue())

    def test_missing_config_exits_1(self):
        (self.root / "config" / "filters.json").unlink()
        with mock.patch.object(collector, "fetch_text") as fetch:
            code = run_pipeline()
        self.assertEqual(code, 1)
        fetch.assert_not_called()
        self.assertIn("Config file not found", self.stderr.getvalue())

    def test_run_returns_130_on_keyboard_interrupt(self):
        with mock.patch.object(collector, "run_pipeline",
                               side_effect=KeyboardInterrupt):
            code = run()
        self.assertEqual(code, 130)

    def test_run_returns_1_on_root_error(self):
        from jobhunter.root import RootError
        with mock.patch.object(collector, "run_pipeline",
                               side_effect=RootError("JOB_HUNTER_ROOT not set")):
            code = run()
        self.assertEqual(code, 1)
        self.assertIn("JOB_HUNTER_ROOT", self.stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
