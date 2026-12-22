"""Tests for jobhunter.evalpipeline.completeness (embed-shell guard) and
jobhunter.evalpipeline.recovery (generic ATS-embed recovery).

Regression context: a Greenhouse-embed shell page ("Loading..." + marketing
text) used to be extracted as a 'successful' description, so the AI never
saw the real job text (which contained a U.S. citizenship requirement) and
wrongly approved the job.
"""
import unittest
import unittest.mock
import urllib.error

from evalpipeline_support import DomainThrottle, FakeResponse, download_job, make_job, make_opener

from jobhunter.common import http
from jobhunter.evalpipeline import downloader
from jobhunter.evalpipeline.completeness import (
    ats_candidate_urls,
    extraction_suspicion,
    find_ats_urls,
    is_ats_url,
)
from jobhunter.evalpipeline.recovery import (
    find_job_id_candidates,
    recover_description,
)


# Real-world-shaped fixtures. The shell mirrors the Seneca Holdings embed
# page: "Loading..." placeholder, marketing copy, Greenhouse loader script,
# gh_jid in the URL. The loader JS contains the real embed URL as a bare
# string; the embed page contains the actual description.
SHELL_HTML = """<html><head><title>Jobs</title></head><body>
<div class="careers-content">
Jobs David Oei 2025-09-05T13:43:32+00:00
Loading...

- Don't just work. Work with purpose.
Find your perfect role, and let's make a difference together.

## Don\u2019t Just Work. Work With Purpose.

At Seneca Holdings, we believe that a great workplace starts with a strong
sense of purpose and community, with many more words of corporate marketing
copy filling out this shell page so that it is not trivially short.
</div>
<script src="https://boards.greenhouse.io/embed/job_board/js?for=shinvestmentsllc"></script>
</body></html>"""

LOADER_JS = """var Grnhse = Grnhse || {};
Grnhse.Settings = {
  targetDomain: 'https://job-boards.greenhouse.io',
  scrollOnLoad: true,
  autoLoad: true,
  boardURI: 'https://job-boards.greenhouse.io/embed/job_board?for=shinvestmentsllc',
  applicationURI: 'https://job-boards.greenhouse.io/embed/job_app?for=shinvestmentsllc',
  baseURI: 'https://senecaholdings.com/jobs/',
  iFrameWidth: '100%'
};
"""

EMBED_HTML = """<html><body>
<div id="job">
<h1>IT Junior Developer</h1>
<p>Western Door Federal is seeking an IT Junior Developer to support a
federal technology modernization initiative.</p>
<h2>Basic Qualifications:</h2>
<ul>
<li>5+ years of professional software development experience.</li>
<li>U.S. citizenship and ability to pass an HSPD-12 Tier 2 background
investigation and obtain a federal Personal Identity Verification (PIV)
card.</li>
</ul>
</div>
</body></html>"""

JOB_URL = "https://senecaholdings.com/jobs/?gh_jid=4766149005"


class TestAtsDetection(unittest.TestCase):
    def test_is_ats_url(self):
        self.assertTrue(is_ats_url("https://boards.greenhouse.io/embed/x"))
        self.assertTrue(is_ats_url("https://job-boards.greenhouse.io/x"))
        self.assertTrue(is_ats_url("https://jobs.lever.co/acme"))
        self.assertTrue(is_ats_url("https://api.ashbyhq.com/x"))
        self.assertFalse(is_ats_url("https://example.com/greenhouse.io"))
        self.assertFalse(is_ats_url("https://notgreenhouse.io/x"))
        self.assertFalse(is_ats_url("ftp://boards.greenhouse.io/x"))
        self.assertFalse(is_ats_url("not a url"))

    def test_find_ats_urls_finds_attrs_and_bare(self):
        html = ('<script src="https://boards.greenhouse.io/embed/job_board/js?for=x"></script>'
                'var u = "https://jobs.lever.co/acme/123";'
                '<a href="https://example.com/careers">careers</a>')
        found = find_ats_urls(html)
        self.assertIn("https://boards.greenhouse.io/embed/job_board/js?for=x", found)
        self.assertIn("https://jobs.lever.co/acme/123", found)
        self.assertNotIn("https://example.com/careers", found)

    def test_candidate_urls_filter_non_job_paths(self):
        # A bare ATS homepage link is not a recovery candidate.
        html = '<a href="https://boards.greenhouse.io/">powered by</a>' \
               '<script src="https://boards.greenhouse.io/embed/job_board/js?for=x"></script>'
        self.assertEqual(ats_candidate_urls(html),
                         ["https://boards.greenhouse.io/embed/job_board/js?for=x"])


class TestExtractionSuspicion(unittest.TestCase):
    def test_shell_marker_detected(self):
        text = ("Jobs David Oei 2025-09-05T13:43:32+00:00\n"
                "Loading...\n\n- Don't just work. Work with purpose.")
        suspicious, reasons = extraction_suspicion(
            "<html><body>small</body></html>", text, "container")
        self.assertTrue(suspicious)
        self.assertIn("shell_marker", reasons)

    def test_tiny_text_on_large_page(self):
        html = "<html><body>" + ("x" * 40000) + "</body></html>"
        suspicious, reasons = extraction_suspicion(html, "short text", "generic-body")
        self.assertTrue(suspicious)
        self.assertIn("tiny_text_on_large_page", reasons)

    def test_ats_embed_with_short_extraction(self):
        html = SHELL_HTML + "<p>irrelevant</p>"
        suspicious, reasons = extraction_suspicion(
            html, "Some brief text that is clearly not the full job post.",
            "container")
        self.assertTrue(suspicious)
        self.assertIn("ats_embed_with_short_extraction", reasons)

    def test_trusted_methods_never_suspicious(self):
        html = "<html><body>" + ("x" * 40000) + "</body></html>"
        for method in ("json-ld", "microdata", "platform:indeed"):
            suspicious, _ = extraction_suspicion(html, "short", method)
            self.assertFalse(suspicious, method)

    def test_normal_page_not_suspicious(self):
        html = ("<html><body><div class='job-description'>"
                + "We are hiring a senior engineer. " * 200
                + "</div></body></html>")
        suspicious, reasons = extraction_suspicion(html, "x" * 3000, "container")
        self.assertFalse(suspicious)
        self.assertEqual(reasons, [])

    def test_real_seneca_shell_extraction_is_suspicious(self):
        """The exact text the buggy pipeline extracted from the Seneca page."""
        real_extraction = (
            "Jobs David Oei 2025-09-05T13:43:32+00:00\n"
            "Loading...\n"
            "\n"
            "- Don't just work. Work with purpose.\n"
            "Find your perfect role, and let's make a difference together.\n"
            "\n"
            "## Don\u2019t Just Work. Work With Purpose.\n"
            "\n"
            "At Seneca Holdings, we believe that a great workplace starts "
            "with a strong sense of purpose and community."
        )
        suspicious, reasons = extraction_suspicion(
            SHELL_HTML, real_extraction, "container")
        self.assertTrue(suspicious)
        self.assertIn("shell_marker", reasons)


class TestJobIdCandidates(unittest.TestCase):
    def test_from_url_query(self):
        self.assertEqual(
            find_job_id_candidates("https://x.com/jobs/?gh_jid=4766149005"),
            ["4766149005"])
        self.assertEqual(
            find_job_id_candidates("https://x.com/jobs/1?token=abc123"),
            ["abc123"])

    def test_from_shell_html(self):
        self.assertEqual(
            find_job_id_candidates("https://x.com/jobs/", 'data-gh_jid="4766149005"'),
            ["4766149005"])

    def test_no_false_ids(self):
        self.assertEqual(
            find_job_id_candidates("https://x.com/jobs/?utm_source=abc"), [])


class TestRecoverDescription(unittest.TestCase):
    def _io(self, bodies):
        """fetch/extract pair backed by a URL->body map."""
        def fetch(url):
            return bodies.get(url)

        def extract(html):
            from jobhunter.evalpipeline.extractor import extract_description
            return extract_description(html)

        return fetch, extract

    def test_one_hop_direct_embed(self):
        embed_url = "https://boards.greenhouse.io/embed/job_app?for=x&token=1"
        shell = f'<iframe src="{embed_url}"></iframe>'
        fetch, extract = self._io({embed_url: EMBED_HTML})
        result = recover_description(shell, "https://x.com/jobs/", fetch, extract)
        self.assertIsNotNone(result)
        text, _ = result
        self.assertIn("U.S. citizenship", text)

    def test_two_hop_via_loader_js_with_token(self):
        loader_url = "https://boards.greenhouse.io/embed/job_board/js?for=shinvestmentsllc"
        tokenized = ("https://job-boards.greenhouse.io/embed/job_app"
                     "?for=shinvestmentsllc&token=4766149005")
        fetch, extract = self._io({
            loader_url: LOADER_JS,
            tokenized: EMBED_HTML,
        })
        result = recover_description(SHELL_HTML, JOB_URL, fetch, extract)
        self.assertIsNotNone(result)
        text, _ = result
        self.assertIn("U.S. citizenship", text)
        self.assertIn("HSPD-12", text)

    def test_no_candidates_returns_none(self):
        fetch, extract = self._io({})
        self.assertIsNone(
            recover_description("<html><body>nothing</body></html>",
                                "https://x.com/jobs/", fetch, extract))

    def test_all_candidates_fail_returns_none(self):
        fetch, extract = self._io({})
        shell = '<script src="https://boards.greenhouse.io/embed/job_board/js?for=x"></script>'
        self.assertIsNone(recover_description(shell, JOB_URL, fetch, extract))


class TestDownloadJobRecovery(unittest.TestCase):
    """End-to-end through download_job with a mocked opener."""

    def setUp(self):
        self.throttle = DomainThrottle(min_interval=0.0)
        # Never touch a real browser in tests.
        patcher = unittest.mock.patch.object(downloader, "BROWSER_RENDER_ENABLED", False)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = unittest.mock.patch.object(http.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _opener(self, bodies, missing_raises=True):
        def opener(request, timeout=None):
            body = bodies.get(request.full_url)
            if body is None:
                if missing_raises:
                    raise urllib.error.URLError(f"no mock for {request.full_url}")
                return FakeResponse(b"")
            return FakeResponse(body.encode())

        return opener

    def test_shell_page_recovers_full_description(self):
        loader_url = "https://boards.greenhouse.io/embed/job_board/js?for=shinvestmentsllc"
        tokenized = ("https://job-boards.greenhouse.io/embed/job_app"
                     "?for=shinvestmentsllc&token=4766149005")
        opener = self._opener({
            JOB_URL: SHELL_HTML,
            loader_url: LOADER_JS,
            tokenized: EMBED_HTML,
        })
        record = download_job(
            make_job(url=JOB_URL), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "success")
        self.assertTrue(record.get("extraction_suspicious"))
        self.assertEqual(record.get("recovered_with"), "ats-embed")
        self.assertIn("U.S. citizenship", record["description_text"])
        self.assertIn("HSPD-12", record["description_text"])

    def test_unrecoverable_shell_goes_to_failed_not_success(self):
        # No ATS URLs referenced at all: recovery impossible. The shell text
        # must NOT be reported as a valid success (that was the bug).
        shell = ("<html><body><div>"
                 "Jobs David Oei 2025-09-05T13:43:32+00:00\nLoading...\n"
                 + "Marketing copy paragraph. " * 20
                 + "</div></body></html>")
        opener = self._opener({JOB_URL: shell})
        record = download_job(
            make_job(url=JOB_URL), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "failed")
        self.assertEqual(record["error_kind"], "embed_shell_unrecovered")
        self.assertIsNone(record["description_text"])

    def test_normal_page_untouched(self):
        from evalpipeline_support import SAMPLE_HTML
        opener = self._opener({"https://example.com/job/1": SAMPLE_HTML})
        record = download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "success")
        self.assertNotIn("extraction_suspicious", record)
        self.assertIn("reside in the United States", record["description_text"])


if __name__ == "__main__":
    unittest.main()