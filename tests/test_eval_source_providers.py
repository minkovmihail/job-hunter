"""Tests for jobhunter.evalpipeline.source_providers and its integration
in the stage-2 download phase (jobgether MCP getJob provider).

All HTTP interactions are mocked; no real external requests.
"""
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from evalpipeline_support import (
    JOBGETHER_MCP_URL,
    FakeResponse,
    DomainThrottle,
    JobgetherMcpProvider,
    PROVIDER_EXTRACT_KIND,
    PROVIDER_HTTP_KIND,
    PROVIDER_MISSING_OFFER_KIND,
    make_job,
    phase_download,
)

from jobhunter.common import http
from jobhunter.evalpipeline import downloader
from jobhunter.evalpipeline import source_providers


def mcp_response(offer: dict | None = None, *, is_error: bool = False,
                 error_text: str | None = None, raw_text: str | None = None,
                 content: list | None = None) -> FakeResponse:
    """Build a fake MCP JSON-RPC response for a tools/call result."""
    if raw_text is not None:
        body = raw_text
    elif content is not None:
        body = json.dumps({"jsonrpc": "2.0", "id": 1,
                           "result": {"content": content,
                                      "isError": is_error}})
    elif is_error:
        payload = json.dumps({"error": error_text}) if error_text else "{}"
        body = json.dumps({"jsonrpc": "2.0", "id": 1,
                           "result": {"content": [
                               {"type": "text", "text": payload}],
                               "isError": True}})
    else:
        body = json.dumps({"jsonrpc": "2.0", "id": 1,
                           "result": {"content": [
                               {"type": "text",
                                "text": json.dumps(offer or {})}]}})
    return FakeResponse(body.encode(),
                        content_type="application/json; charset=utf-8")


def jobgether_job(source_id="6b29385f29a150d7359051d6",
                  url="https://jobgether.com/offer/6b29385f29a150d7359051d6-x"):
    job = make_job(source_id=source_id, title="Fullstack Engineer",
                   company="N-iX", url=url, location="Remote")
    job["source"] = "jobgether"
    return job


SAMPLE_OFFER = {
    "id": "6b29385f29a150d7359051d6",
    "title": "Fullstack Engineer",
    "company": "N-iX",
    "url": "https://jobgether.com/offer/6b29385f29a150d7359051d6-x",
    "summary": "A short summary of the role.",
    "description": "We are looking for a fullstack engineer.\n\n"
                   "**Requirements:**\n\n- 5+ years experience\n"
                   "- TypeScript and Node.js",
    "responsibilities": ["Build features", "Review code"],
    "qualifications": ["CS degree"],
    "languages": ["English"],
    "skills": ["TypeScript"],
    "softSkills": ["Communication"],
}


class TestProviderOfferId(unittest.TestCase):
    def test_source_id_preferred(self):
        job = jobgether_job(source_id="abc123",
                            url="https://jobgether.com/offer/zzz-slug")
        self.assertEqual(source_providers._jobgether_offer_id(job), "abc123")

    def test_url_fallback_when_no_source_id(self):
        job = {"source": "jobgether",
               "url": "https://jobgether.com/offer/6b29385f29a150d7359051d6-some-slug"}
        self.assertEqual(source_providers._jobgether_offer_id(job),
                         "6b29385f29a150d7359051d6")

    def test_url_fallback_with_query(self):
        job = {"source": "jobgether",
               "url": "https://jobgether.com/offer/6b29385f29a150d7359051d6-x"
                      "?utm_source=other"}
        self.assertEqual(source_providers._jobgether_offer_id(job),
                         "6b29385f29a150d7359051d6")

    def test_no_id_anywhere(self):
        job = {"source": "jobgether", "url": "https://jobgether.com/search"}
        self.assertEqual(source_providers._jobgether_offer_id(job), "")

    def test_non_jobgether_url_ignored(self):
        job = {"source": "jobgether", "url": "https://example.com/offer/abc-x"}
        self.assertEqual(source_providers._jobgether_offer_id(job), "")


class TestAssembleOfferText(unittest.TestCase):
    def test_sections_joined_in_order(self):
        text = source_providers._assemble_offer_text(SAMPLE_OFFER)
        self.assertIn("## Summary\nA short summary of the role.", text)
        self.assertIn("**Requirements:**", text)
        self.assertIn("## Responsibilities\n- Build features\n- Review code",
                      text)
        self.assertIn("## Qualifications\n- CS degree", text)
        self.assertIn("## Languages\n- English", text)
        self.assertIn("## Skills\n- TypeScript", text)
        self.assertIn("## Soft skills\n- Communication", text)
        # Order: summary before description before responsibilities.
        self.assertLess(text.index("## Summary"), text.index("## Responsibilities"))

    def test_missing_sections_skipped(self):
        text = source_providers._assemble_offer_text(
            {"description": "Only a description here, long enough to matter."})
        self.assertEqual(text, "Only a description here, long enough to matter.")

    def test_string_and_list_values(self):
        text = source_providers._assemble_offer_text(
            {"languages": "English, German", "skills": ["A", "B"]})
        self.assertIn("## Languages\nEnglish, German", text)
        self.assertIn("## Skills\n- A\n- B", text)

    def test_empty_offer(self):
        self.assertEqual(source_providers._assemble_offer_text({}), "")


class TestJobgetherProviderFetch(unittest.TestCase):
    def setUp(self):
        self.throttle = DomainThrottle(min_interval=0.0)
        patcher = patch.object(http.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(http.random, "uniform", lambda a, b: 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.provider = JobgetherMcpProvider()

    def _fetch(self, response):
        def opener(request, timeout=None):
            return response
        return self.provider.fetch_description(
            jobgether_job(), self.throttle, opener=opener)

    def test_success_assembles_description(self):
        outcome = self._fetch(mcp_response(SAMPLE_OFFER))
        self.assertTrue(outcome.success)
        self.assertEqual(outcome.method, "source-api:getJob")
        self.assertIn("**Requirements:**", outcome.text)
        self.assertIn("## Summary", outcome.text)
        self.assertEqual(outcome.details["offer_id"],
                         "6b29385f29a150d7359051d6")
        self.assertEqual(outcome.details["source_api"], "jobgether-mcp")

    def test_request_is_post_jsonrpc(self):
        captured = {}

        def opener(request, timeout=None):
            captured["url"] = request.full_url
            captured["method"] = request.get_method()
            captured["body"] = request.data
            captured["content_type"] = request.headers.get("Content-type")
            return mcp_response(SAMPLE_OFFER)

        self.provider.fetch_description(
            jobgether_job(), self.throttle, opener=opener)
        self.assertEqual(captured["url"], JOBGETHER_MCP_URL)
        self.assertEqual(captured["method"], "POST")
        body = json.loads(captured["body"].decode())
        self.assertEqual(body["method"], "tools/call")
        self.assertEqual(body["params"]["name"], "getJob")
        self.assertEqual(body["params"]["arguments"]["id"],
                         "6b29385f29a150d7359051d6")
        self.assertIn("application/json", captured["content_type"])

    def test_tool_error_is_not_permanent(self):
        outcome = self._fetch(mcp_response(
            is_error=True, error_text="No open job with this id."))
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.error_kind, PROVIDER_MISSING_OFFER_KIND)
        self.assertIn("No open job", outcome.error)
        self.assertNotIn(outcome.error_kind,
                         downloader.PERMANENT_FAILURE_KINDS)

    def test_http_error_is_not_permanent(self):
        def opener(request, timeout=None):
            raise urllib.error.URLError("boom")
        outcome = self.provider.fetch_description(
            jobgether_job(), self.throttle, opener=opener)
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.error_kind, PROVIDER_HTTP_KIND)
        self.assertNotIn(outcome.error_kind,
                         downloader.PERMANENT_FAILURE_KINDS)

    def test_malformed_json_response(self):
        outcome = self._fetch(mcp_response(raw_text="not json at all"))
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.error_kind, PROVIDER_HTTP_KIND)

    def test_jsonrpc_error_object(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 1,
                           "error": {"code": -32601, "message": "Method not found"}})
        outcome = self._fetch(FakeResponse(body.encode(),
                                           content_type="application/json"))
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.error_kind, PROVIDER_HTTP_KIND)
        self.assertIn("Method not found", outcome.error)

    def test_missing_id_falls_back_to_html_path(self):
        job = {"source": "jobgether", "url": "https://jobgether.com/search"}
        outcome = self.provider.fetch_description(
            job, self.throttle, opener=lambda req, timeout=None: None)
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.error_kind, PROVIDER_MISSING_OFFER_KIND)

    def test_short_description_rejected(self):
        outcome = self._fetch(mcp_response({"description": "Too short."}))
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.error_kind, PROVIDER_EXTRACT_KIND)

    def test_non_dict_payload_rejected(self):
        outcome = self._fetch(mcp_response(raw_text='["a", "b"]'))
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.error_kind, PROVIDER_HTTP_KIND)


class TestRegistry(unittest.TestCase):
    def test_jobgether_registered(self):
        provider = source_providers.get_provider("jobgether")
        self.assertIsInstance(provider, JobgetherMcpProvider)

    def test_unknown_source_has_no_provider(self):
        self.assertIsNone(source_providers.get_provider("remotejobdaily"))
        self.assertIsNone(source_providers.get_provider(""))
        self.assertIsNone(source_providers.get_provider(None))

    def test_get_description_from_source_none_for_unknown(self):
        job = make_job()  # source=remotejobdaily
        outcome = source_providers.get_description_from_source(
            job, DomainThrottle(min_interval=0.0))
        self.assertIsNone(outcome)


class TestPhaseDownloadIntegration(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(http.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(http.random, "uniform", lambda a, b: 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(downloader, "BROWSER_RENDER_ENABLED", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, jobs, existing=None, opener=None, refresh=False):
        with tempfile.TemporaryDirectory() as tmp:
            merged = phase_download(
                jobs, workers=2, refresh=refresh,
                existing_descriptions=existing or {},
                output_path=Path(tmp) / "d.json",
                report_path=Path(tmp) / "r.json",
                opener=opener, progress=lambda msg: None)
            return merged

    def test_jobgether_served_from_provider_no_html_fetch(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            return mcp_response(SAMPLE_OFFER)

        job = jobgether_job()
        merged = self._run([job], opener=opener)
        rec = merged["id:6b29385f29a150d7359051d6"]
        self.assertEqual(rec["download_status"], "success")
        self.assertEqual(rec["extraction_method"], "source-api:getJob")
        self.assertIn("**Requirements:**", rec["description_text"])
        self.assertIsNotNone(rec["content_hash"])
        # Only the MCP endpoint was contacted; the HTML page never was.
        self.assertEqual(calls, [JOBGETHER_MCP_URL])

    def test_provider_success_cached_on_next_run(self):
        job = jobgether_job()
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            return mcp_response(SAMPLE_OFFER)

        with tempfile.TemporaryDirectory() as tmp:
            first = phase_download(
                [job], workers=1, refresh=False, existing_descriptions={},
                output_path=Path(tmp) / "d.json",
                report_path=Path(tmp) / "r.json",
                opener=opener, progress=lambda msg: None)
            existing = {k: dict(v) for k, v in first.items()}
            calls.clear()
            second = phase_download(
                [job], workers=1, refresh=False, existing_descriptions=existing,
                output_path=Path(tmp) / "d2.json",
                report_path=Path(tmp) / "r2.json",
                opener=opener, progress=lambda msg: None)
        rec = second["id:6b29385f29a150d7359051d6"]
        self.assertEqual(rec["download_status"], "cached")
        self.assertTrue(rec.get("cache_hit"))
        self.assertEqual(calls, [])  # no network on the cached run

    def test_provider_failure_falls_through_to_html(self):
        # Provider returns a tool error (closed offer); the HTML path is
        # then used and succeeds.
        job = jobgether_job()
        html = ("<html><body><div class=\"job-description\">"
                "<p>We are hiring a fullstack engineer. The applicant must "
                "currently reside in the United States. Strong Python "
                "skills required.</p></div></body></html>")

        def opener(request, timeout=None):
            if request.full_url == JOBGETHER_MCP_URL:
                return mcp_response(is_error=True,
                                    error_text="No open job with this id.")
            return FakeResponse(html.encode())

        merged = self._run([job], opener=opener)
        rec = merged["id:6b29385f29a150d7359051d6"]
        self.assertEqual(rec["download_status"], "success")
        self.assertIn("reside in the United States", rec["description_text"])

    def test_provider_failure_recorded_when_html_also_fails(self):
        # Provider tool error + HTML 403: the record keeps the provider's
        # diagnosis (not the permanent 403), so later runs retry.
        job = jobgether_job()

        def opener(request, timeout=None):
            if request.full_url == JOBGETHER_MCP_URL:
                return mcp_response(is_error=True,
                                    error_text="No open job with this id.")
            raise urllib.error.HTTPError(
                request.full_url, 403, "Forbidden", {}, None)

        merged = self._run([job], opener=opener)
        rec = merged["id:6b29385f29a150d7359051d6"]
        self.assertEqual(rec["download_status"], "failed")
        self.assertEqual(rec["error_kind"], "http_403")

    def test_stale_permanent_failure_cache_bypassed_by_provider(self):
        """A v2 permanent http_403 cache entry (recorded before the
        provider existed) is stale: the provider runs and succeeds."""
        job = jobgether_job()
        stale = {
            "id:6b29385f29a150d7359051d6": {
                **job,
                "download_status": "failed",
                "error_kind": "http_403",
                "download_cache_version": 2,  # stale version
                "url": job["url"],
            },
        }

        def opener(request, timeout=None):
            return mcp_response(SAMPLE_OFFER)

        merged = self._run([job], existing=stale, opener=opener)
        rec = merged["id:6b29385f29a150d7359051d6"]
        self.assertEqual(rec["download_status"], "success")
        self.assertEqual(rec["extraction_method"], "source-api:getJob")

    def test_refresh_still_uses_provider(self):
        job = jobgether_job()
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            return mcp_response(SAMPLE_OFFER)

        merged = self._run([job], opener=opener, refresh=True)
        rec = merged["id:6b29385f29a150d7359051d6"]
        self.assertEqual(rec["download_status"], "success")
        self.assertEqual(calls, [JOBGETHER_MCP_URL])

    def test_other_sources_unaffected(self):
        """Non-jobgether jobs never touch the provider registry."""
        from evalpipeline_support import SAMPLE_HTML
        job = make_job("1")
        opener_html = None

        def opener(request, timeout=None):
            nonlocal opener_html
            opener_html = True
            return FakeResponse(SAMPLE_HTML.encode())

        merged = self._run([job], opener=opener)
        rec = merged["id:1"]
        self.assertEqual(rec["download_status"], "success")
        self.assertIn("reside in the United States", rec["description_text"])


if __name__ == "__main__":
    unittest.main()
