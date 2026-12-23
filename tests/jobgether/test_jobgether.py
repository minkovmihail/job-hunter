"""Unit tests for the jobgether.com collector.

Covers the site-specific pieces that must stay in sync with the real
Jobgether API (verified against live responses):

- ``fetcher``: API URL building (params, page omission, postedWithin
  range) + response-envelope parsing (jobs list, hasMore, malformed
  bodies)
- ``parser``: offer parsing (identity validation, location geo-string
  → regions mapping, experience/contract/jobFunctions/salaryRange
  field handling), salary-range reference parser
- ``filters``: keyword gate semantics (API search includes skills) and
  the delegation to the shared deterministic evaluate()
- ``collector``: offer normalization + location/regions derivation,
  pagination stop conditions (hasMore, stale offer on page 2+, empty
  page, MAX_PAGES guard), first-page FetchError propagation, and a full
  end-to-end ``run_pipeline()`` against a temporary repo root with a
  stubbed ``fetch_text`` (no network access).

JSON fixtures mirror the real API response shape (see parser.py
docstring), including its quirks: ``postedAt`` full ISO timestamps,
comma-separated geo location strings, empty ``experience``, absent
``salaryRange`` unless salary filters were sent.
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

from jobhunter.collectors.jobgether import collector
from jobhunter.collectors.jobgether.collector import (
    NAME,
    _crawl_keyword,
    _is_too_old,
    _normalize_job,
    _page_has_stale,
    _posted_within_days,
    run_pipeline,
    run,
)
from jobhunter.collectors.jobgether.fetcher import (
    API_URL,
    build_search_url,
    parse_page,
)
from jobhunter.collectors.jobgether.filters import (
    evaluate_jobgether,
    keyword_matches,
)
from jobhunter.collectors.jobgether.parser import (
    parse_offer,
    parse_salary_range,
    salary_text,
)

NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# JSON fixtures mirroring the real API response (see parser.py docstring).
# ---------------------------------------------------------------------------

def _offer(job_id: str = "6b2b24d929a150d73599989d",
           title: str = "Senior Angular Developer",
           company: str = "Acme Corp",
           url: str | None = None,
           location: str = "Europe, European Union, EMEA, Spain",
           remote: str = "Full Remote",
           contract: str = "Full time",
           experience: str = "Senior (5-10 years)",
           functions: list[str] | None = None,
           posted_at: str = "2026-12-20T10:30:00.000Z",
           salary: str | None = None) -> dict:
    return {
        "id": job_id,
        "title": title,
        "company": company,
        "url": url or f"https://jobgether.com/offer/{job_id}-senior-angular-developer",
        "location": location,
        "remote": remote,
        "contractType": contract,
        "experience": experience,
        "jobFunctions": functions if functions is not None else ["Angular Developer", "TypeScript"],
        "postedAt": posted_at,
        **({"salaryRange": salary} if salary is not None else {}),
    }


def _page(jobs: list[dict], *, page: int = 1, has_more: bool = True) -> str:
    return json.dumps({
        "jobs": jobs,
        "pagination": {"page": page, "limit": 25, "hasMore": has_more},
    })


# ---------------------------------------------------------------------------
# fetcher.py — API URL building and envelope parsing
# ---------------------------------------------------------------------------

class TestFetcher(unittest.TestCase):
    def test_build_search_url_defaults(self):
        url = build_search_url("angular")
        self.assertEqual(url,
                         "https://jobgether.com/astroapi/ai/jobs.json"
                         "?keyword=angular&limit=25&sort=date")
        self.assertTrue(url.startswith(API_URL))

    def test_build_search_url_page_one_omits_page_param(self):
        url = build_search_url("react", page=1)
        self.assertNotIn("page=", url)

    def test_build_search_url_pagination(self):
        url = build_search_url("react", page=3)
        self.assertIn("page=3", url)
        self.assertIn("keyword=react", url)

    def test_build_search_url_posted_within_in_range(self):
        url = build_search_url("angular", page=2, posted_within_days=7)
        self.assertIn("postedWithin=7", url)

    def test_build_search_url_posted_within_out_of_range_omitted(self):
        # 0 and 91+ are server-rejected; the builder must not send them.
        self.assertNotIn("postedWithin", build_search_url("angular", posted_within_days=0))
        self.assertNotIn("postedWithin", build_search_url("angular", posted_within_days=91))

    def test_build_search_url_encodes_spaces(self):
        url = build_search_url("full stack developer")
        self.assertIn("keyword=full+stack+developer", url)

    def test_parse_page_ok(self):
        body = _page([_offer("1"), _offer("2")], has_more=True)
        parsed = parse_page(body)
        self.assertEqual(len(parsed["jobs"]), 2)
        self.assertTrue(parsed["has_more"])

    def test_parse_page_last_page(self):
        parsed = parse_page(_page([_offer("1")], has_more=False))
        self.assertFalse(parsed["has_more"])

    def test_parse_page_empty_jobs(self):
        parsed = parse_page(_page([]))
        self.assertEqual(parsed["jobs"], [])
        self.assertTrue(parsed["has_more"])  # envelope carries the real flag

    def test_parse_page_malformed_json_raises(self):
        with self.assertRaises(ValueError):
            parse_page("<html>Just a moment...</html>")

    def test_parse_page_not_object_raises(self):
        with self.assertRaises(ValueError):
            parse_page('["not", "an", "object"]')

    def test_parse_page_missing_jobs_raises(self):
        with self.assertRaises(ValueError):
            parse_page('{"pagination": {"page": 1}}')

    def test_parse_page_missing_pagination_defaults(self):
        # No pagination block: has_more degrades to False (crawl stops).
        parsed = parse_page('{"jobs": []}')
        self.assertFalse(parsed["has_more"])


# ---------------------------------------------------------------------------
# parser.py — offer parsing
# ---------------------------------------------------------------------------

class TestParseOffer(unittest.TestCase):
    def test_parse_offer_fields(self):
        job = parse_offer(_offer())
        self.assertEqual(job["source_id"], "6b2b24d929a150d73599989d")
        self.assertEqual(job["title"], "Senior Angular Developer")
        self.assertEqual(job["company"], "Acme Corp")
        self.assertEqual(job["url"],
                         "https://jobgether.com/offer/6b2b24d929a150d73599989d-senior-angular-developer")
        self.assertEqual(job["location_geo"], "Europe, European Union, EMEA, Spain")
        self.assertEqual(job["regions"], ["Europe"])
        self.assertEqual(job["posted_at"], "2026-12-20T10:30:00+00:00")
        self.assertEqual(job["seniority"], "Senior (5-10 years)")
        self.assertEqual(job["contract"], "Full time")
        self.assertEqual(job["work_format"], "Full Remote")
        self.assertEqual(job["skills"], ["Angular Developer", "TypeScript"])
        self.assertEqual(job["salary_text"], "")
        self.assertIsNone(job["salary_value"])
        self.assertEqual(job["raw"]["id"], "6b2b24d929a150d73599989d")

    def test_parse_offer_salary_range_kept_as_text(self):
        job = parse_offer(_offer(salary="48000-72000 EUR"))
        self.assertEqual(job["salary_text"], "48000-72000 EUR")
        self.assertIsNone(job["salary_value"])  # never guessed (conservative)

    def test_parse_offer_experience_empty_is_none(self):
        job = parse_offer(_offer(experience=""))
        self.assertIsNone(job["seniority"])

    def test_parse_offer_missing_fields_degrade(self):
        job = parse_offer({"id": "1", "title": "T", "url": "https://jobgether.com/offer/1-t"})
        self.assertEqual(job["company"], "")
        self.assertEqual(job["location_geo"], "")
        self.assertEqual(job["regions"], [])
        self.assertIsNone(job["posted_at"])
        self.assertEqual(job["skills"], [])
        self.assertIsNone(job["contract"])
        self.assertIsNone(job["seniority"])
        self.assertEqual(job["salary_text"], "")

    def test_regions_continent(self):
        cases = [
            ("Europe, European Union, EMEA, Spain", ["Europe"]),
            ("North America, Latin America, Mexico", ["North America"]),
            ("South America, Latin America, Brazil", ["South America"]),
            ("Europe", ["Europe"]),
            ("Anywhere, United States", ["Worldwide"]),
            ("Anywhere", ["Worldwide"]),
            ("United States", ["United States"]),
            ("", []),
        ]
        for location, expected in cases:
            job = parse_offer(_offer(location=location))
            self.assertEqual(job["regions"], expected, location)

    def test_malformed_offer_skipped_with_warning(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertIsNone(parse_offer({"id": "", "title": "", "url": ""}))
            self.assertIsNone(parse_offer({"id": "1", "title": "T", "url": "ftp://x"}))
            self.assertIsNone(parse_offer("not a dict"))
        self.assertIn("WARNING", stderr.getvalue())
        self.assertIn("skipping", stderr.getvalue())

    def test_parse_offer_non_dict_skipped(self):
        with redirect_stderr(io.StringIO()):
            self.assertIsNone(parse_offer(None))


class TestSalaryRange(unittest.TestCase):
    def test_parse_salary_range_plain(self):
        self.assertEqual(parse_salary_range("48000-72000 EUR"), (48000.0, 72000.0))

    def test_parse_salary_range_equal(self):
        self.assertEqual(parse_salary_range("65760-65760 USD"), (65760.0, 65760.0))

    def test_parse_salary_range_thousands(self):
        self.assertEqual(parse_salary_range("1,200,000-1,500,000 USD"), (1200000.0, 1500000.0))

    def test_parse_salary_range_invalid(self):
        self.assertEqual(parse_salary_range("up to 35,000 PLN"), (None, None))
        self.assertEqual(parse_salary_range(None), (None, None))
        self.assertEqual(parse_salary_range(""), (None, None))

    def test_salary_text_normalizes(self):
        self.assertEqual(salary_text(" 48000-72000 EUR "), "48000-72000 EUR")
        self.assertEqual(salary_text(None), "")
        self.assertEqual(salary_text("65760-65760 USD"), "65760-65760 USD")


# ---------------------------------------------------------------------------
# filters.py — keyword gate + delegation
# ---------------------------------------------------------------------------

def _job(**overrides) -> dict:
    job = {
        "source": NAME,
        "source_id": "1",
        "title": "Senior Angular Developer",
        "company": "Acme Corp",
        "url": "https://jobgether.com/offer/1-senior-angular-developer",
        "location": "Remote",
        "location_geo": "Europe, European Union, EMEA, Spain",
        "category": None,
        "regions": ["Europe"],
        "posted_at": "2026-12-20T10:30:00+00:00",
        "salary_text": "",
        "salary_value": None,
        "seniority": "Senior (5-10 years)",
        "contract": "Full time",
        "work_format": "Full Remote",
        "skills": ["Angular Developer", "TypeScript"],
        "description": None,
        "raw": {},
    }
    job.update(overrides)
    return job


class TestFilters(unittest.TestCase):
    def test_skills_match_wins_over_shared_evaluate(self):
        # API search covers job functions (skills); the shared evaluate()
        # (title+company only) must not reject a skills-only match.
        job = _job(title="Backend Engineer", company="OtherCo",
                   skills=["React Native"])
        reasons = evaluate_jobgether(job, {"include_keywords": ["react"]}, NOW)
        self.assertNotIn("no_include_keyword_match", reasons)

    def test_no_skills_match_rejected(self):
        job = _job(title="Backend Engineer", company="OtherCo", skills=[])
        reasons = evaluate_jobgether(job, {"include_keywords": ["angular"]}, NOW)
        self.assertIn("no_include_keyword_match", reasons)

    def test_empty_keywords_is_noop(self):
        job = _job(title="Backend Engineer", company="OtherCo", skills=[])
        reasons = evaluate_jobgether(job, {"include_keywords": []}, NOW)
        self.assertEqual(reasons, [])

    def test_region_filter_passes_europe(self):
        cfg = {"include_keywords": [], "regions": ["Europe", "Worldwide"]}
        self.assertEqual(evaluate_jobgether(_job(), cfg, NOW), [])

    def test_region_filter_rejects_unclassified(self):
        cfg = {"include_keywords": [], "regions": ["Europe", "Worldwide"]}
        job = _job(regions=[])
        reasons = evaluate_jobgether(job, cfg, NOW)
        self.assertIn("region_not_allowed", reasons)

    def test_location_remote_passes_configured_remote(self):
        cfg = {"include_keywords": [], "locations": ["Remote", "Anywhere"]}
        self.assertEqual(evaluate_jobgether(_job(), cfg, NOW), [])

    def test_location_geo_string_is_not_matched(self):
        # location_geo must not leak into the location filter (the shared
        # evaluate() only sees location="Remote").
        cfg = {"include_keywords": [], "locations": ["Europe"]}
        reasons = evaluate_jobgether(_job(location="Remote"), cfg, NOW)
        self.assertIn("location_not_allowed", reasons)

    def test_stale_job_rejected(self):
        cfg = {"include_keywords": [], "posted_within_days": 2}
        job = _job(posted_at="2026-12-10T10:30:00+00:00")
        reasons = evaluate_jobgether(job, cfg, NOW)
        self.assertIn("outside_posting_age_window", reasons)

    def test_missing_posted_at_rejected(self):
        cfg = {"include_keywords": [], "posted_within_days": 2}
        job = _job(posted_at=None)
        reasons = evaluate_jobgether(job, cfg, NOW)
        self.assertIn("posting_date_unknown", reasons)

    def test_salary_minimum_rejects_unknown_salary(self):
        cfg = {"include_keywords": [], "minimum_salary_value": 50000}
        reasons = evaluate_jobgether(_job(), cfg, NOW)
        self.assertIn("salary_below_minimum_or_unknown", reasons)

    def test_seniority_configured_but_unknown_rejected(self):
        cfg = {"include_keywords": [], "seniority": ["Senior"]}
        reasons = evaluate_jobgether(_job(), cfg, NOW)
        self.assertIn("seniority_not_allowed", reasons)

    def test_contract_configured_but_unknown_rejected(self):
        cfg = {"include_keywords": [], "contract_types": ["Full-time"]}
        reasons = evaluate_jobgether(_job(), cfg, NOW)
        self.assertIn("contract_not_allowed", reasons)

    def test_exclude_keywords(self):
        cfg = {"include_keywords": [], "exclude_keywords": ["angular"]}
        reasons = evaluate_jobgether(_job(), cfg, NOW)
        self.assertIn("excluded_keyword:angular", reasons)


# ---------------------------------------------------------------------------
# collector.py — normalization + helpers
# ---------------------------------------------------------------------------

class TestNormalize(unittest.TestCase):
    def test_normalize_job_schema(self):
        parsed = parse_offer(_offer())
        job = _normalize_job(parsed)
        self.assertEqual(job["source"], NAME)
        self.assertEqual(job["source_id"], "6b2b24d929a150d73599989d")
        self.assertEqual(job["title"], "Senior Angular Developer")
        self.assertEqual(job["location"], "Remote")
        self.assertEqual(job["location_geo"], "Europe, European Union, EMEA, Spain")
        self.assertEqual(job["regions"], ["Europe"])
        self.assertEqual(job["category"], None)
        self.assertIsNone(job["salary_value"])
        self.assertEqual(job["skills"], ["Angular Developer", "TypeScript"])
        self.assertIsNone(job["description"])
        self.assertEqual(job["raw"]["id"], "6b2b24d929a150d73599989d")

    def test_normalize_job_missing_fields_degrade(self):
        parsed = parse_offer({"id": "2", "title": "T", "url": "https://jobgether.com/offer/2-t"})
        job = _normalize_job(parsed)
        self.assertEqual(job["company"], "")
        self.assertEqual(job["location_geo"], "")
        self.assertEqual(job["regions"], [])
        self.assertIsNone(job["posted_at"])
        self.assertEqual(job["skills"], [])
        self.assertEqual(job["salary_text"], "")
        self.assertEqual(job["raw"], {"id": "2", "title": "T",
                                       "url": "https://jobgether.com/offer/2-t"})


class TestPostedWithinDays(unittest.TestCase):
    def test_in_range(self):
        self.assertEqual(_posted_within_days({"posted_within_days": 2}), 2)
        self.assertEqual(_posted_within_days({"posted_within_days": 90}), 90)
        self.assertEqual(_posted_within_days({"posted_within_days": 1}), 1)

    def test_out_of_range(self):
        self.assertIsNone(_posted_within_days({"posted_within_days": 0}))
        self.assertIsNone(_posted_within_days({"posted_within_days": 91}))

    def test_missing_or_invalid(self):
        self.assertIsNone(_posted_within_days({}))
        self.assertIsNone(_posted_within_days({"posted_within_days": None}))
        self.assertIsNone(_posted_within_days({"posted_within_days": "abc"}))
        # A numeric string within range is a valid config value.
        self.assertEqual(_posted_within_days({"posted_within_days": "2"}), 2)


class TestIsTooOld(unittest.TestCase):
    def test_stale_offer(self):
        offer = {"postedAt": "2026-12-10T10:30:00.000Z"}
        self.assertTrue(_is_too_old(offer, NOW, {"posted_within_days": 2}))

    def test_fresh_offer(self):
        offer = {"postedAt": "2026-12-21T09:00:00.000Z"}
        self.assertFalse(_is_too_old(offer, NOW, {"posted_within_days": 2}))

    def test_missing_date_not_stale(self):
        self.assertFalse(_is_too_old({"postedAt": None}, NOW, {"posted_within_days": 2}))
        self.assertFalse(_is_too_old({}, NOW, {"posted_within_days": 2}))

    def test_no_window_configured(self):
        offer = {"postedAt": "2020-01-01T00:00:00.000Z"}
        self.assertFalse(_is_too_old(offer, NOW, {}))

    def test_page_has_stale(self):
        offers = [_offer(posted_at="2026-12-21T09:00:00.000Z"),
                  _offer(posted_at="2026-12-01T09:00:00.000Z")]
        self.assertTrue(_page_has_stale(offers, NOW, {"posted_within_days": 2}))
        self.assertFalse(_page_has_stale(offers[:1], NOW, {"posted_within_days": 2}))


# ---------------------------------------------------------------------------
# collector._crawl_keyword — pagination + stop conditions
# ---------------------------------------------------------------------------

class TestCrawlKeyword(unittest.TestCase):
    def setUp(self):
        self.cfg = {"posted_within_days": 2}
        self.pages = {}  # page number -> json body
        self.calls = []

        def fake_fetch(url, **kwargs):
            self.calls.append(url)
            if "page=" in url:
                page = int(url.split("page=")[1].split("&")[0])
            else:
                page = 1
            if page not in self.pages:
                raise AssertionError(f"unexpected page fetch: {url}")
            return self.pages[page]

        self.fetch_patch = mock.patch.object(collector, "fetch_text", side_effect=fake_fetch)
        self.fetch_patch.start()
        self.addCleanup(self.fetch_patch.stop)

    def test_single_page_crawl_stops_at_has_more_false(self):
        self.pages[1] = _page([_offer("1")], has_more=False)
        offers = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([o["source_id"] for o in offers], ["1"])
        self.assertEqual(len(self.calls), 1)
        self.assertIn("postedWithin=2", self.calls[0])  # server-side window used

    def test_pagination_follows_has_more(self):
        self.pages[1] = _page([_offer("1"), _offer("2")], has_more=True)
        self.pages[2] = _page([_offer("3")], has_more=False)
        offers = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([o["source_id"] for o in offers], ["1", "2", "3"])
        self.assertEqual(len(self.calls), 2)

    def test_stale_offer_on_page_2_stops_crawl(self):
        # Newest-first: page 2 has an offer older than the 2-day window,
        # so the crawl must stop without fetching page 3.
        self.pages[1] = _page([_offer("1")], has_more=True)
        self.pages[2] = _page([_offer("2", posted_at="2026-12-01T10:30:00.000Z")], has_more=True)
        self.pages[3] = _page([_offer("3")], has_more=False)
        offers = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([o["source_id"] for o in offers], ["1", "2"])
        self.assertEqual(len(self.calls), 2)  # page 3 never fetched

    def test_stale_offer_on_page_1_does_not_stop(self):
        # Page 1 may carry pinned offers in a non-strict order: never
        # stop on a stale page-1 offer.
        self.pages[1] = _page([_offer("1"), _offer("2", posted_at="2026-11-01T10:30:00.000Z")],
                              has_more=True)
        self.pages[2] = _page([_offer("3")], has_more=False)
        offers = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([o["source_id"] for o in offers], ["1", "2", "3"])

    def test_empty_page_ends_crawl(self):
        self.pages[1] = _page([_offer("1")], has_more=True)
        self.pages[2] = _page([], has_more=False)
        offers = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([o["source_id"] for o in offers], ["1"])
        self.assertEqual(len(self.calls), 2)

    def test_malformed_page_ends_crawl_with_warning(self):
        self.pages[1] = _page([_offer("1")], has_more=True)
        self.pages[2] = "<html>Just a moment...</html>"
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            offers = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([o["source_id"] for o in offers], ["1"])
        self.assertIn("WARNING", stderr.getvalue())

    def test_malformed_offer_skipped_not_fatal(self):
        self.pages[1] = _page([_offer("1"), {"id": "", "title": "", "url": ""},
                               _offer("2")], has_more=False)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            offers = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([o["source_id"] for o in offers], ["1", "2"])
        self.assertIn("WARNING", stderr.getvalue())

    def test_first_page_fetch_error_propagates(self):
        from jobhunter.common.http import FetchError
        with mock.patch.object(collector, "fetch_text",
                               side_effect=FetchError("boom", url="u", kind="network")):
            with self.assertRaises(FetchError):
                _crawl_keyword("angular", NOW, self.cfg)

    def test_later_page_fetch_error_ends_crawl_gracefully(self):
        from jobhunter.common.http import FetchError
        self.pages[1] = _page([_offer("1")], has_more=True)
        stderr = io.StringIO()

        def fetch(url, **kwargs):
            self.calls.append(url)
            if "page=2" in url:
                raise FetchError("boom", url=url, kind="network")
            return self.pages[1]

        with mock.patch.object(collector, "fetch_text", side_effect=fetch):
            with redirect_stderr(stderr):
                offers = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([o["source_id"] for o in offers], ["1"])
        self.assertIn("WARNING", stderr.getvalue())

    def test_no_window_configured_crawls_all_pages(self):
        # Without posted_within_days there is no stale stop and no
        # server-side window: the crawl runs to hasMore=False.
        self.cfg = {}
        self.pages[1] = _page([_offer("1")], has_more=True)
        self.pages[2] = _page([_offer("2", posted_at="2026-11-01T10:30:00.000Z")], has_more=True)
        self.pages[3] = _page([_offer("3")], has_more=False)
        offers = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([o["source_id"] for o in offers], ["1", "2", "3"])
        self.assertEqual(len(self.calls), 3)
        self.assertNotIn("postedWithin", self.calls[0])  # no server-side window

    def test_max_pages_guard(self):
        # Malformed pagination (hasMore always True): the MAX_PAGES cap
        # (10) ends the crawl instead of looping forever.
        for page in range(1, 12):
            self.pages[page] = _page([_offer(str(page))], has_more=True)
        offers = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual(len(offers), 10)
        self.assertEqual(len(self.calls), 10)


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
            "locations": ["Remote"],
            "regions": ["Europe", "Worldwide"],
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

    def _run(self, pages: dict[int, str]):
        """Run run_pipeline with fetch_text stubbed from ``pages``.

        The pipeline clock is pinned to the test's fixed ``NOW`` so the
        fixtures' posted dates stay deterministic (the suite must not
        depend on the real system date).
        """
        calls = []

        def fake_fetch(url, **kwargs):
            calls.append(url)
            page = int(url.split("page=")[1].split("&")[0]) if "page=" in url else 1
            if page not in pages:
                raise AssertionError(f"unexpected fetch: {url}")
            return pages[page]

        with mock.patch.object(collector, "fetch_text", side_effect=fake_fetch):
            return run_pipeline(now=NOW), calls

    def _read(self, rel: str):
        return json.loads((self.root / rel).read_text(encoding="utf-8"))

    def test_success_writes_all_exports_and_updates_db(self):
        pages = {1: _page([_offer("796")], has_more=False)}

        code, calls = self._run(pages)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(len(calls), 1)
        self.assertIn("keyword=angular", calls[0])
        self.assertIn("postedWithin=2", calls[0])

        # Raw snapshot.
        snapshot = self._read("data/raw/jobgether/latest.json")
        self.assertEqual(snapshot["source"], NAME)
        self.assertEqual(snapshot["count"], 1)
        self.assertEqual(snapshot["jobs"][0]["source_id"], "796")
        self.assertEqual(snapshot["jobs"][0]["posted_at"], "2026-12-20T10:30:00+00:00")
        self.assertEqual(snapshot["jobs"][0]["location"], "Remote")
        self.assertEqual(snapshot["jobs"][0]["location_geo"],
                         "Europe, European Union, EMEA, Spain")

        # Keyword matches export.
        kw = self._read("data/processed/keyword_matches.json")
        self.assertEqual(kw["count"], 1)
        self.assertEqual(kw["jobs"][0]["source_id"], "796")

        # Shortlist: job passes all filters (remote, Europe, angular, fresh).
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
        self.assertEqual(rows, [("jobgether", "796", 1)])

        # all_jobs.json export.
        self.assertEqual(self._read("data/processed/all_jobs.json")["count"], 1)

    def test_skills_only_match_counts_as_keyword_match(self):
        # The API search covers job functions; a skills-only match must
        # not be rejected as no_include_keyword_match.
        offer = _offer("797", title="Backend Engineer", company="OtherCo",
                       functions=["React Native"])
        cfg = dict(self.cfg, include_keywords=["react"])
        (self.root / "config" / "filters.json").write_text(json.dumps(cfg))
        pages = {1: _page([offer], has_more=False)}
        code, _ = self._run(pages)
        self.assertEqual(code, 0, self.stderr.getvalue())
        kw = self._read("data/processed/keyword_matches.json")
        self.assertEqual(kw["count"], 1)
        # The shared evaluate() (title+company only) rejects it, but the
        # skills-aware gate keeps it out of the rejection reasons.
        rejected = self._read("data/processed/rejected_jobs.json")
        self.assertEqual(rejected["count"], 0)
        shortlist = self._read("data/processed/shortlist.json")
        self.assertEqual(shortlist["count"], 1)

    def test_stale_job_is_rejected(self):
        offer = _offer("798", posted_at="2026-12-10T10:30:00.000Z")
        pages = {1: _page([offer], has_more=False)}
        code, _ = self._run(pages)
        self.assertEqual(code, 0, self.stderr.getvalue())

        rejected = self._read("data/processed/rejected_jobs.json")
        self.assertEqual(rejected["count"], 1)
        self.assertIn("outside_posting_age_window",
                      rejected["jobs"][0]["_rejection_reasons"])
        self.assertEqual(self._read("data/processed/shortlist.json")["count"], 0)

    def test_missing_posted_at_rejected_as_unknown_date(self):
        offer = _offer("799", posted_at="")
        pages = {1: _page([offer], has_more=False)}
        code, _ = self._run(pages)
        self.assertEqual(code, 0, self.stderr.getvalue())
        rejected = self._read("data/processed/rejected_jobs.json")
        self.assertEqual(rejected["count"], 1)
        self.assertIn("posting_date_unknown", rejected["jobs"][0]["_rejection_reasons"])

    def test_region_rejected(self):
        # North America region is not in the configured [Europe, Worldwide].
        offer = _offer("800", location="North America, Latin America, Mexico")
        pages = {1: _page([offer], has_more=False)}
        code, _ = self._run(pages)
        self.assertEqual(code, 0, self.stderr.getvalue())
        rejected = self._read("data/processed/rejected_jobs.json")
        self.assertEqual(rejected["count"], 1)
        self.assertIn("region_not_allowed", rejected["jobs"][0]["_rejection_reasons"])

    def test_worldwide_region_passes(self):
        offer = _offer("801", location="Anywhere, United States")
        pages = {1: _page([offer], has_more=False)}
        code, _ = self._run(pages)
        self.assertEqual(code, 0, self.stderr.getvalue())
        shortlist = self._read("data/processed/shortlist.json")
        self.assertEqual(shortlist["count"], 1)

    def test_no_keywords_configured_treats_all_as_matches(self):
        self.cfg["include_keywords"] = []
        (self.root / "config" / "filters.json").write_text(
            json.dumps(self.cfg), encoding="utf-8"
        )
        pages = {1: _page([_offer("802")], has_more=False)}
        code, calls = self._run(pages)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertIn("keyword=", calls[0])  # empty keyword = all offers
        self.assertIn("keyword=&", calls[0])
        kw = self._read("data/processed/keyword_matches.json")
        self.assertEqual(kw["count"], 1)

    def test_all_fetch_failures_preserve_outputs_and_exit_1(self):
        from jobhunter.common.http import FetchError
        with mock.patch.object(collector, "fetch_text",
                               side_effect=FetchError("boom", url="u", kind="network")):
            code = run_pipeline(now=NOW)
        self.assertEqual(code, 1)
        self.assertIn("preserving previous outputs", self.stderr.getvalue())
        # Nothing written.
        self.assertFalse((self.root / "data" / "raw" / "jobgether" / "latest.json").exists())
        self.assertFalse((self.root / "data" / "jobs.sqlite3").exists())

    def test_no_jobs_collected_exits_1_with_warning(self):
        pages = {1: _page([], has_more=False)}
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

    def test_duplicate_offers_across_keywords_unioned_by_id(self):
        # The API may return the same offer id on several keyword searches;
        # the union must keep one entry per id.
        self.cfg["include_keywords"] = ["angular", "react"]
        (self.root / "config" / "filters.json").write_text(
            json.dumps(self.cfg), encoding="utf-8"
        )
        pages = {
            1: _page([_offer("900", title="Angular Developer")], has_more=False),
        }
        # Second keyword's page: same offer id with a different title.
        pages2 = {1: _page([_offer("900", title="React + Angular Engineer")], has_more=False)}

        calls = []

        def fake_fetch(url, **kwargs):
            calls.append(url)
            if "keyword=react" in url:
                return pages2[1]
            return pages[1]

        with mock.patch.object(collector, "fetch_text", side_effect=fake_fetch):
            code = run_pipeline(now=NOW)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(len(calls), 2)
        snapshot = self._read("data/raw/jobgether/latest.json")
        self.assertEqual(snapshot["count"], 1)
        self.assertEqual(snapshot["jobs"][0]["source_id"], "900")


if __name__ == "__main__":
    unittest.main()
