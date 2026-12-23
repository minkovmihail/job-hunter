"""Tests for jobhunter.common.storage: deterministic evaluation, dedup,
SQLite ingestion and shortlist export.
"""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from jobhunter.common.storage import (
    connect,
    dedup_key,
    evaluate,
    export_shortlist,
    ingest,
    parse_posted,
    shortlisted_jobs,
)


def _job(**overrides):
    job = {
        "source": "remotejobdaily",
        "source_id": "1",
        "title": "Python Engineer",
        "company": "Example Co",
        "url": "https://example.com/job/1",
        "location": "Remote - Europe",
        "regions": ["Europe"],
        "category": "Engineering",
        "contract": "Full-time",
        "seniority": "Mid-level",
        "salary_value": 70000,
        "posted_at": "2026-12-17T05:33",
    }
    job.update(overrides)
    return job


def _cfg(**overrides):
    cfg = {
        "include_keywords": [],
        "exclude_keywords": [],
        "locations": [],
        "regions": [],
        "categories": [],
        "contract_types": [],
        "seniority": [],
        "minimum_salary_value": None,
        "exclude_companies": [],
        "posted_within_days": None,
    }
    cfg.update(overrides)
    return cfg


class TestDedupKey(unittest.TestCase):
    def test_source_id_wins(self):
        self.assertEqual(
            dedup_key({"source_id": "123", "url": "https://a.example.com/x"}),
            dedup_key({"source_id": "123", "url": "https://b.example.com/y"}),
        )

    def test_url_fallback_strips_trailing_slash(self):
        self.assertEqual(
            dedup_key({"source_id": None, "url": "https://example.com/job"}),
            dedup_key({"source_id": None, "url": "https://example.com/job/"}),
        )

    def test_title_company_location_fallback(self):
        key = dedup_key({"source_id": None, "url": "", "title": "T",
                         "company": "C", "location": "L"})
        self.assertEqual(len(key), 64)  # sha256 hex


class TestParsePosted(unittest.TestCase):
    def test_iso_with_z(self):
        d = parse_posted("2026-12-17T05:33:00Z")
        self.assertIsNotNone(d)
        self.assertEqual(d.tzinfo, timezone.utc)

    def test_naive_assumed_utc(self):
        d = parse_posted("2026-12-17T05:33")
        self.assertIsNotNone(d)
        self.assertEqual(d.tzinfo, timezone.utc)

    def test_invalid_and_empty(self):
        self.assertIsNone(parse_posted("not a date"))
        self.assertIsNone(parse_posted(""))
        self.assertIsNone(parse_posted(None))


class TestEvaluate(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)

    def test_no_filters_passes(self):
        self.assertEqual(evaluate(_job(), _cfg(), self.now), [])

    def test_include_keyword_and_index_match(self):
        cfg = _cfg(include_keywords=["angular"])
        job = _job(source_id="2147", title="Software Engineer")
        self.assertIn("no_include_keyword_match", evaluate(job, cfg, self.now))
        self.assertEqual(
            evaluate(job, cfg, self.now, index_match_ids={"2147"}), [])
        job_url = _job(source_id=None, url="https://example.com/angular-role",
                       title="Software Engineer")
        self.assertIn("no_include_keyword_match", evaluate(job_url, cfg, self.now))
        self.assertEqual(
            evaluate(job_url, cfg, self.now,
                     index_match_urls={"https://example.com/angular-role"}), [])

    def test_exclude_keyword(self):
        cfg = _cfg(exclude_keywords=["intern"])
        self.assertIn("excluded_keyword:intern",
                      evaluate(_job(title="Python Intern"), cfg, self.now))

    def test_location_region_category_contract_seniority(self):
        cfg = _cfg(locations=["asia"], regions=["asia"],
                   categories=["design"], contract_types=["part-time"],
                   seniority=["senior"])
        reasons = evaluate(_job(), cfg, self.now)
        for reason in ("location_not_allowed", "region_not_allowed",
                       "category_not_allowed", "contract_not_allowed",
                       "seniority_not_allowed"):
            self.assertIn(reason, reasons)

    def test_salary_minimum(self):
        cfg = _cfg(minimum_salary_value=80000)
        self.assertIn("salary_below_minimum_or_unknown",
                      evaluate(_job(), cfg, self.now))
        self.assertNotIn("salary_below_minimum_or_unknown",
                         evaluate(_job(salary_value=90000), cfg, self.now))

    def test_posted_window(self):
        cfg = _cfg(posted_within_days=7)
        self.assertNotIn("outside_posting_age_window",
                         evaluate(_job(), cfg, self.now))
        cfg = _cfg(posted_within_days=1)
        self.assertIn("outside_posting_age_window",
                      evaluate(_job(), cfg, self.now))
        self.assertIn("posting_date_unknown",
                      evaluate(_job(posted_at=None), cfg, self.now))

    def test_excluded_company(self):
        cfg = _cfg(exclude_companies=["example"])
        self.assertIn("excluded_company", evaluate(_job(), cfg, self.now))


class TestIngestAndExport(unittest.TestCase):
    def test_upsert_and_export(self):
        now = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
        job = _job()
        cfg = _cfg()
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "db.sqlite"
            out = Path(tmp) / "short.json"
            self.assertEqual(ingest([job], cfg, db, now)["inserted"], 1)
            self.assertEqual(ingest([job], cfg, db, now)["updated"], 1)
            self.assertEqual(export_shortlist(db, out), 1)
            self.assertEqual(json.loads(out.read_text())[0]["title"],
                             "Python Engineer")

    def test_rejected_jobs_not_exported(self):
        now = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
        cfg = _cfg(exclude_companies=["example"])
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "db.sqlite"
            out = Path(tmp) / "short.json"
            stats = ingest([_job()], cfg, db, now)
            self.assertEqual(stats["rejected"], 1)
            self.assertEqual(export_shortlist(db, out), 0)

    def test_connect_creates_parent_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "nested" / "dir" / "db.sqlite"
            db = connect(db_path)
            db.close()
            self.assertTrue(db_path.exists())

    def test_shortlisted_jobs_returns_only_passing(self):
        now = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
        pass_cfg = _cfg()
        fail_cfg = _cfg(exclude_companies=["example"])
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "db.sqlite"
            ingest([_job()], pass_cfg, db, now)
            ingest([_job(source_id="2", company="Example Co")], fail_cfg, db, now)
            jobs = shortlisted_jobs(db)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["source_id"], "1")
        self.assertEqual(jobs[0]["title"], "Python Engineer")

    def test_shortlisted_jobs_newest_first(self):
        old = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
        new = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "db.sqlite"
            ingest([_job(source_id="old", posted_at="2026-12-01T05:33")],
                   _cfg(), db, old)
            ingest([_job(source_id="new", posted_at="2026-12-20T05:33")],
                   _cfg(), db, new)
            jobs = shortlisted_jobs(db)
        self.assertEqual([j["source_id"] for j in jobs], ["new", "old"])

    def test_shortlisted_jobs_does_not_create_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "missing.sqlite"
            jobs = shortlisted_jobs(db)
            self.assertEqual(jobs, [])
            self.assertFalse(db.exists())

    def test_shortlisted_jobs_is_read_only(self):
        now = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "db.sqlite"
            ingest([_job()], _cfg(), db, now)
            before = db.read_bytes()
            shortlisted_jobs(db)
            self.assertEqual(db.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
