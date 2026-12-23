"""Tests for jobhunter.evalpipeline.report: pretty HTML results report."""
import json
import re
import tempfile
import unittest
from pathlib import Path

from evalpipeline_support import (
    export_decisions,
    job_key,
    make_job,
    sha256_text,
    write_html_report,
)


def _decision_jobs():
    """Four jobs with distinct posted_at values and sources."""
    j1 = make_job("1", title="Old Job", company="OldCo",
                  url="https://example.com/old")
    j1["posted_at"] = "2026-12-01T08:00"
    j2 = make_job("2", title="Newest Job", company="NewCo",
                  url="https://example.com/newest")
    j2["posted_at"] = "2026-12-20T09:00"
    j3 = make_job("3", title="Middle Job", company="MidCo",
                  url="https://example.com/middle")
    j3["posted_at"] = "2026-12-10T09:00"
    j4 = make_job("4", title="No Date Job", company="DatelessCo",
                  url="https://example.com/nodate")
    j4["posted_at"] = None
    return [j1, j2, j3, j4]


def _write_decision_files(out_dir: Path):
    """Export four jobs into approved/rejected/review with fixed decisions."""
    jobs = _decision_jobs()
    descriptions = {}
    for job in jobs:
        descriptions[job_key(job)] = {
            **job, "download_status": "success",
            "description_text": "Remote, worldwide.",
            "content_hash": sha256_text("Remote, worldwide."),
        }
    evaluations = {
        job_key(jobs[0]): {"job_key": job_key(jobs[0]), "status": "evaluated",
                           "decision": "incompatible"},
        job_key(jobs[1]): {"job_key": job_key(jobs[1]), "status": "evaluated",
                           "decision": "compatible"},
        job_key(jobs[2]): {"job_key": job_key(jobs[2]), "status": "evaluated",
                           "decision": "uncertain"},
        job_key(jobs[3]): {"job_key": job_key(jobs[3]), "status": "error",
                           "decision": None, "error": "AI down"},
    }
    export_decisions(jobs, descriptions, evaluations, out_dir)
    return jobs


class TestHtmlReport(unittest.TestCase):
    def _render(self, tmp, **kwargs):
        _write_decision_files(Path(tmp))
        return write_html_report(Path(tmp), **kwargs).read_text(encoding="utf-8")

    def test_sections_and_headers(self):
        with tempfile.TemporaryDirectory() as tmp:
            html = self._render(tmp)
        self.assertIn('id="approved"', html)
        self.assertIn('id="review"', html)
        self.assertIn('id="rejected"', html)
        self.assertLess(html.index('id="approved"'), html.index('id="review"'))
        self.assertLess(html.index('id="review"'), html.index('id="rejected"'))
        for header in ("Title", "Posted At", "Company", "Source", "Category"):
            self.assertIn(f"<th>{header}</th>", html)

    def test_rows_sorted_newest_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            html = self._render(tmp)
        # Approved contains only job 2 (compatible).
        approved = html[html.index('id="approved"'):html.index('id="review"')]
        self.assertIn("Newest Job", approved)
        self.assertNotIn("Old Job", approved)
        # Review contains job 3 (uncertain) and job 4 (error, no date).
        review = html[html.index('id="review"'):html.index('id="rejected"')]
        self.assertLess(review.index("Middle Job"), review.index("No Date Job"))

    def test_title_links_to_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            html = self._render(tmp)
        self.assertIn('<a href="https://example.com/newest"', html)
        self.assertIn("Newest Job</a>", html)

    def test_review_reason_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            html = self._render(tmp)
        review = html[html.index('id="review"'):html.index('id="rejected"')]
        self.assertIn("<th>Reason</th>", review)
        self.assertIn("uncertain", review)
        self.assertIn("AI down", review)
        # The Reason column exists in every section (approved/rejected show
        # the decision reason; review shows the review reason).
        approved = html[html.index('id="approved"'):html.index('id="review"')]
        self.assertIn("<th>Reason</th>", approved)

    def test_html_escaping(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            jobs = [make_job("1", title='A & B <script>', company="Co\"X",
                             url="https://example.com/?a=1&b=2")]
            jobs[0]["posted_at"] = "2026-12-01T08:00"
            export_decisions(jobs, {}, {}, out)
            html = write_html_report(out).read_text(encoding="utf-8")
        self.assertIn("A &amp; B &lt;script&gt;", html)
        self.assertNotIn("<script>", html)
        self.assertIn("https://example.com/?a=1&amp;b=2", html)
        self.assertIn("Co&quot;X", html)

    def test_missing_files_render_empty_sections(self):
        with tempfile.TemporaryDirectory() as tmp:
            html = write_html_report(Path(tmp)).read_text(encoding="utf-8")
        self.assertIn('id="approved"', html)
        self.assertIn("No jobs", html)

    def test_posted_at_missing_renders_dash(self):
        with tempfile.TemporaryDirectory() as tmp:
            html = self._render(tmp)
        review = html[html.index('id="review"'):html.index('id="rejected"')]
        # Job 4 has no posted_at.
        self.assertIn("&mdash;", review)

    def test_atomic_write_leaves_no_tmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            _write_decision_files(out)
            path = write_html_report(out)
            self.assertEqual(path, out / "results.html")
            self.assertTrue(path.exists())
            self.assertFalse(list(out.glob("*.tmp")))

    def test_no_escaped_braces_in_css(self):
        with tempfile.TemporaryDirectory() as tmp:
            html = self._render(tmp)
        self.assertNotIn("{{", html)
        self.assertNotIn("}}", html)
        # CSS variables survived formatting.
        self.assertIn("color-scheme: light dark;", html)


if __name__ == "__main__":
    unittest.main()
