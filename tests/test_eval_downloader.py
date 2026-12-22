"""Tests for jobhunter.evalpipeline.downloader: retry policy, error classification,
download diagnostics, download phase and caching.

Mirrors the original test classes TestRetryAndClassification,
TestDownloadDiagnostics, TestDownloading and TestCaching.
"""
import json
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from evalpipeline_support import (
    MAX_RETRIES,
    PERMANENT_FAILURE_KINDS,
    RETRY_AFTER_CAP,
    RETRY_BACKOFF_CAP,
    SAMPLE_HTML,
    DomainThrottle,
    FakeResponse,
    HTTPException,
    _backoff_delay,
    _classify_http_status,
    _parse_retry_after,
    download_job,
    download_url,
    make_job,
    make_opener,
    phase_download,
    sha256_text,
)

from jobhunter.common import http
from jobhunter.evalpipeline import downloader


class TestRetryAndClassification(unittest.TestCase):
    """HTTP robustness: retry policy, Retry-After, error classification."""

    def setUp(self):
        self.throttle = DomainThrottle(min_interval=0.0)
        # Keep retries fast.
        patcher = patch.object(http.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(http.random, "uniform", lambda a, b: 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_http_error_subclasses(self):
        # http.client.HTTPException must be imported for the in-test check.
        import http.client
        self.assertTrue(issubclass(http.client.IncompleteRead, HTTPException))

    def test_permanent_failure_kinds(self):
        self.assertEqual(
            PERMANENT_FAILURE_KINDS,
            frozenset({"http_401", "http_403", "http_404", "http_410"}),
        )
        for kind in ("http_429", "http_5xx", "timeout", "network"):
            self.assertNotIn(kind, PERMANENT_FAILURE_KINDS)

    def test_classify_http_status(self):
        self.assertEqual(_classify_http_status(401), "http_401")
        self.assertEqual(_classify_http_status(403), "http_403")
        self.assertEqual(_classify_http_status(404), "http_404")
        self.assertEqual(_classify_http_status(410), "http_410")
        self.assertEqual(_classify_http_status(429), "http_429")
        self.assertEqual(_classify_http_status(500), "http_5xx")
        self.assertEqual(_classify_http_status(503), "http_5xx")
        self.assertEqual(_classify_http_status(418), "http_4xx")

    def test_parse_retry_after_seconds_and_cap(self):
        self.assertEqual(_parse_retry_after("120"), 120.0)
        self.assertEqual(_parse_retry_after("9999"), RETRY_AFTER_CAP)
        self.assertIsNone(_parse_retry_after(None))
        self.assertIsNone(_parse_retry_after("abc"))

    def test_parse_retry_after_http_date(self):
        from email.utils import format_datetime
        from datetime import datetime, timedelta, timezone
        when = datetime.now(timezone.utc) + timedelta(seconds=30)
        value = _parse_retry_after(format_datetime(when))
        self.assertIsNotNone(value)
        self.assertGreater(value, 25)
        self.assertLessEqual(value, 31)

    def test_backoff_delay_exponential_and_retry_after_wins(self):
        self.assertEqual(_backoff_delay(0, None), 1.0)  # jitter patched to 0
        self.assertEqual(_backoff_delay(1, None), 2.0)
        self.assertEqual(_backoff_delay(2, None), 4.0)
        # Backoff is capped.
        self.assertLessEqual(_backoff_delay(20, None), RETRY_BACKOFF_CAP)
        # Explicit Retry-After wins over the computed backoff.
        self.assertEqual(_backoff_delay(0, 42.0), 42.0)

    def test_429_retried_then_succeeds(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            if len(calls) == 1:
                raise urllib.error.HTTPError(
                    request.full_url, 429, "Too Many Requests",
                    {"Retry-After": "7"}, None)
            return FakeResponse(SAMPLE_HTML.encode())

        result = download_url("https://example.com/job/1", opener=opener)
        self.assertIsNone(result["error"])
        self.assertEqual(result["http_status"], 200)
        self.assertEqual(len(calls), 2)
        self.assertEqual(result["retries"], 1)
        self.assertTrue(result["html"])

    def test_429_exhausts_retries_as_temporary(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            raise urllib.error.HTTPError(
                request.full_url, 429, "Too Many Requests", {}, None)

        result = download_url("https://example.com/job/1", opener=opener)
        self.assertEqual(result["error"], "HTTP 429")
        self.assertEqual(result["error_kind"], "http_429")
        self.assertEqual(result["retries"], MAX_RETRIES)
        self.assertEqual(len(calls), MAX_RETRIES + 1)

    def test_5xx_retried(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, 500, "ISE", {}, None)

        result = download_url("https://example.com/job/1", opener=opener)
        self.assertEqual(result["error_kind"], "http_5xx")
        self.assertEqual(result["retries"], MAX_RETRIES)

    def test_permanent_status_not_retried(self):
        for status, kind in ((401, "http_401"), (403, "http_403"),
                             (404, "http_404"), (410, "http_410")):
            calls = []

            def opener(request, timeout=None):
                calls.append(request.full_url)
                raise urllib.error.HTTPError(request.full_url, status, "No", {}, None)

            result = download_url("https://example.com/job/1", opener=opener)
            self.assertEqual(result["error_kind"], kind)
            self.assertEqual(result["retries"], 0)
            self.assertEqual(len(calls), 1)

    def test_timeout_retried_then_reported(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            raise TimeoutError("timed out")

        result = download_url("https://example.com/job/1", opener=opener)
        self.assertEqual(result["error_kind"], "timeout")
        self.assertEqual(result["retries"], MAX_RETRIES)
        self.assertEqual(len(calls), MAX_RETRIES + 1)

    def test_network_error_retried_and_reported(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            raise urllib.error.URLError("dns failure")

        result = download_url("https://example.com/job/1", opener=opener)
        self.assertEqual(result["error_kind"], "network")
        self.assertIn("URLError", result["error"])
        self.assertEqual(result["retries"], MAX_RETRIES)

    def test_invalid_url_not_fetched(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            return FakeResponse(SAMPLE_HTML.encode())

        result = download_url("not a url", opener=opener)
        self.assertEqual(result["error_kind"], "invalid_url")
        self.assertIn("invalid URL", result["error"])
        self.assertEqual(calls, [])

    def test_browser_style_headers_sent(self):
        captured = {}

        def opener(request, timeout=None):
            captured.update(dict(request.headers))
            return FakeResponse(SAMPLE_HTML.encode())

        download_url("https://example.com/job/1", opener=opener)
        # urllib normalizes header capitalization (Accept-language).
        headers_lower = {k.lower(): v for k, v in captured.items()}
        self.assertTrue(headers_lower.get("user-agent", "").startswith("Mozilla/5.0"))
        self.assertIn("accept-language", headers_lower)
        self.assertEqual(headers_lower.get("accept-encoding"), "identity")


class TestDownloadDiagnostics(unittest.TestCase):
    """error_kind / retry diagnostics on the per-job record."""

    def setUp(self):
        self.throttle = DomainThrottle(min_interval=0.0)
        patcher = patch.object(http.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(http.random, "uniform", lambda a, b: 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_http_403_error_kind(self):
        opener = make_opener({
            "https://example.com/job/1": urllib.error.HTTPError(
                "https://example.com/job/1", 403, "Forbidden", {}, None)
        })
        record = download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "failed")
        self.assertEqual(record["error_kind"], "http_403")
        self.assertEqual(record["retries"], 0)

    def test_http_404_error_kind(self):
        opener = make_opener({
            "https://example.com/job/1": urllib.error.HTTPError(
                "https://example.com/job/1", 404, "Not Found", {}, None)
        })
        record = download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["error_kind"], "http_404")

    def test_network_failure_error_kind(self):
        opener = make_opener({
            "https://example.com/job/1": urllib.error.URLError("dns failure")
        })
        record = download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["error_kind"], "network")
        self.assertGreater(record["retries"], 0)

    def test_timeout_error_kind(self):
        opener = make_opener({
            "https://example.com/job/1": TimeoutError("timed out")
        })
        record = download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["error_kind"], "timeout")

    def test_javascript_required_error_kind(self):
        html = (b'<html><head><title>App</title></head><body><div id="root">'
                b'</div><noscript>You need to enable JavaScript to run this '
                b'app.</noscript></body></html>')
        opener = make_opener({"https://example.com/job/1": FakeResponse(html)})
        record = download_job(make_job(), self.throttle, opener=opener,
                              allow_browser_fallback=False)
        self.assertEqual(record["download_status"], "failed")
        self.assertEqual(record["error_kind"], "javascript_required")
        self.assertIn("JavaScript", record["download_error"])

    def test_missing_description_error_kind(self):
        opener = make_opener({
            "https://example.com/job/1": FakeResponse(
                b"<html><body><nav>Home Jobs About</nav></body></html>")
        })
        record = download_job(make_job(), self.throttle, opener=opener,
                              allow_browser_fallback=False)
        self.assertEqual(record["download_status"], "failed")
        self.assertEqual(record["error_kind"], "missing_description")

    def test_empty_body_error_kind(self):
        opener = make_opener({
            "https://example.com/job/1": FakeResponse(b"<html><body></body></html>")
        })
        record = download_job(make_job(), self.throttle, opener=opener,
                              allow_browser_fallback=False)
        self.assertEqual(record["download_status"], "failed")
        self.assertEqual(record["error_kind"], "missing_description")

    def test_non_html_error_kind(self):
        opener = make_opener({
            "https://example.com/job/1": FakeResponse(
                b"%PDF-1.4 fake", content_type="application/pdf")
        })
        record = download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "failed")
        self.assertEqual(record["error_kind"], "non_html")

    def test_invalid_url_error_kind(self):
        record = download_job(make_job(url="not a url"), self.throttle,
                              opener=make_opener({}))
        self.assertEqual(record["error_kind"], "invalid_url")

    def test_missing_url_error_kind(self):
        record = download_job(make_job(url=""), self.throttle,
                              opener=make_opener({}))
        self.assertEqual(record["error_kind"], "invalid_url")

    def test_success_clears_error_fields(self):
        opener = make_opener({"https://example.com/job/1": FakeResponse(SAMPLE_HTML.encode())})
        record = download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "success")
        self.assertIsNone(record["error_kind"])
        self.assertIsNone(record["download_error"])
        self.assertEqual(record["retries"], 0)

    def test_browser_fallback_only_for_js_pages(self):
        # A normal page must not invoke the browser at all.
        calls = []
        opener = make_opener({"https://example.com/job/1": FakeResponse(SAMPLE_HTML.encode())})
        with patch.object(downloader, "render_with_headless_browser",
                          side_effect=lambda url: calls.append(url) or "<html></html>"):
            record = download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(calls, [])
        self.assertEqual(record["download_status"], "success")

    def test_browser_fallback_recovers_js_page(self):
        js_html = (b'<html><head><title>App</title></head><body><div id="root">'
                   b'</div><noscript>You need to enable JavaScript to run this '
                   b'app.</noscript></body></html>')
        rendered_html = SAMPLE_HTML.encode()

        def fake_render(url):
            return rendered_html.decode()

        opener = make_opener({"https://example.com/job/1": FakeResponse(js_html)})
        with patch.object(downloader, "render_with_headless_browser", side_effect=fake_render):
            record = download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "success")
        self.assertEqual(record["rendered_with"], "headless-browser")
        self.assertIn("reside in the United States", record["description_text"])

    def test_browser_fallback_failure_keeps_original_diagnosis(self):
        js_html = (b'<html><head><title>App</title></head><body><div id="root">'
                   b'</div><noscript>You need to enable JavaScript to run this '
                   b'app.</noscript></body></html>')
        opener = make_opener({"https://example.com/job/1": FakeResponse(js_html)})
        with patch.object(downloader, "render_with_headless_browser", return_value=None):
            record = download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "failed")
        self.assertEqual(record["error_kind"], "javascript_required")
        self.assertIn("JavaScript", record["download_error"])


class TestDownloading(unittest.TestCase):
    def setUp(self):
        self.throttle = DomainThrottle(min_interval=0.0)

    def test_successful_download(self):
        opener = make_opener({"https://example.com/job/1": FakeResponse(SAMPLE_HTML.encode())})
        record = download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "success")
        self.assertEqual(record["http_status"], 200)
        self.assertIsNotNone(record["content_hash"])
        self.assertIn("reside in the United States", record["description_text"])
        # Original metadata preserved
        self.assertEqual(record["source_id"], "1")
        self.assertEqual(record["title"], "Test Job")
        self.assertEqual(record["company"], "Acme")

    def test_redirect_final_url_recorded(self):
        final = "https://boards.example.com/final/job"
        opener = make_opener({
            "https://example.com/job/1": FakeResponse(
                SAMPLE_HTML.encode(), final_url=final)
        })
        record = download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["final_url"], final)
        self.assertEqual(record["download_status"], "success")

    def test_http_403_reported_not_retried(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)

        record = download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "failed")
        self.assertEqual(record["http_status"], 403)
        self.assertIn("403", record["download_error"])
        self.assertEqual(len(calls), 1)  # no retries on 4xx

    def test_http_404_reported(self):
        opener = make_opener({
            "https://example.com/job/1": urllib.error.HTTPError(
                "https://example.com/job/1", 404, "Not Found", {}, None)
        })
        record = download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "failed")
        self.assertEqual(record["http_status"], 404)

    def test_network_failure_reported_not_raised(self):
        opener = make_opener({
            "https://example.com/job/1": urllib.error.URLError("dns failure")
        })
        # Patch sleep/backoff to keep the test fast
        with patch.object(http.time, "sleep"), patch.object(http.random, "uniform", lambda a, b: 0):
            record = download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "failed")
        self.assertIn("URLError", record["download_error"])

    def test_timeout_reported(self):
        opener = make_opener({
            "https://example.com/job/1": TimeoutError("timed out")
        })
        with patch.object(http.time, "sleep"), patch.object(http.random, "uniform", lambda a, b: 0):
            record = download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "failed")

    def test_invalid_url(self):
        record = download_job(make_job(url="not a url"), self.throttle,
                              opener=make_opener({}))
        self.assertEqual(record["download_status"], "failed")
        self.assertIn("invalid URL", record["download_error"])

    def test_missing_url(self):
        record = download_job(make_job(url=""), self.throttle, opener=make_opener({}))
        self.assertEqual(record["download_status"], "failed")

    def test_non_html_response(self):
        opener = make_opener({
            "https://example.com/job/1": FakeResponse(
                b"%PDF-1.4 fake", content_type="application/pdf")
        })
        record = download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "failed")
        self.assertIn("non-HTML", record["download_error"])

    def test_empty_description_body(self):
        opener = make_opener({
            "https://example.com/job/1": FakeResponse(b"<html><body></body></html>")
        })
        record = download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "failed")
        self.assertIn("extraction failed", record["download_error"])

    def test_one_failure_does_not_stop_others(self):
        jobs = [make_job("1", url="https://a.example.com/1"),
                make_job("2", url="https://b.example.com/2"),
                make_job("3", url="https://c.example.com/3")]
        opener = make_opener({
            "https://a.example.com/1": FakeResponse(SAMPLE_HTML.encode()),
            "https://b.example.com/2": urllib.error.URLError("boom"),
            "https://c.example.com/3": FakeResponse(SAMPLE_HTML.encode()),
        })
        with patch.object(http.time, "sleep"), patch.object(http.random, "uniform", lambda a, b: 0):
            with tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "desc.json"
                report = Path(tmp) / "report.json"
                merged = phase_download(jobs, workers=3, refresh=False,
                                        existing_descriptions={},
                                        output_path=out, report_path=report,
                                        opener=opener,
                                        progress=lambda msg: None)
        self.assertEqual(len(merged), 3)
        self.assertEqual(merged["id:1"]["download_status"], "success")
        self.assertEqual(merged["id:2"]["download_status"], "failed")
        self.assertEqual(merged["id:3"]["download_status"], "success")

    def test_concurrent_downloads_actually_concurrent(self):
        """Multiple worker threads run downloads in parallel.

        Uses distinct domains because DomainThrottle intentionally serializes
        requests to the same domain.
        """
        barrier = threading.Barrier(3, timeout=5)
        jobs = [make_job(str(i), url=f"https://host{i}.example.com/{i}")
                for i in range(3)]

        def opener(request, timeout=None):
            barrier.wait()  # all three must be in-flight simultaneously
            return FakeResponse(SAMPLE_HTML.encode())

        with tempfile.TemporaryDirectory() as tmp:
            merged = phase_download(
                jobs, workers=3, refresh=False, existing_descriptions={},
                output_path=Path(tmp) / "d.json", report_path=Path(tmp) / "r.json",
                opener=opener, progress=lambda msg: None)
        self.assertTrue(all(r["download_status"] == "success" for r in merged.values()))


class TestCaching(unittest.TestCase):
    def setUp(self):
        self.throttle = DomainThrottle(min_interval=0.0)
        # Keep retry backoff fast (temporary failures retry up to MAX_RETRIES).
        patcher = patch.object(http.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(http.random, "uniform", lambda a, b: 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run_phase(self, jobs, existing, tmp, refresh=False, opener=None):
        return phase_download(
            jobs, workers=2, refresh=refresh, existing_descriptions=existing,
            output_path=Path(tmp) / "d.json", report_path=Path(tmp) / "r.json",
            opener=opener or make_opener({}), progress=lambda msg: None)

    def test_cache_reuse_same_url(self):
        job = make_job("1")
        existing = {
            "id:1": {**job, "download_status": "success",
                     "download_cache_version": downloader.DOWNLOAD_CACHE_VERSION,
                     "description_text": "old description text here",
                     "content_hash": "abc", "http_status": 200,
                     "final_url": job["url"], "extraction_method": "container",
                     "downloaded_at": "2026-01-01T00:00:00"},
        }
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            return FakeResponse(SAMPLE_HTML.encode())

        with tempfile.TemporaryDirectory() as tmp:
            merged = self._run_phase([job], existing, tmp, opener=opener)
        self.assertEqual(merged["id:1"]["download_status"], "cached")
        self.assertEqual(calls, [])  # no download happened

    def test_stale_cache_version_forces_redownload(self):
        """Cache entries from an older downloader version (e.g. before the
        embed-shell guard) are not reused: they are re-downloaded."""
        job = make_job("1")
        existing = {
            "id:1": {**job, "download_status": "success",
                     "description_text": "old shell text",
                     "content_hash": "abc"},  # no download_cache_version
        }
        opener = make_opener({"https://example.com/job/1": FakeResponse(SAMPLE_HTML.encode())})
        with tempfile.TemporaryDirectory() as tmp:
            merged = self._run_phase([job], existing, tmp, opener=opener)
        self.assertEqual(merged["id:1"]["download_status"], "success")
        self.assertIn("reside in the United States",
                      merged["id:1"]["description_text"])

    def test_no_cache_when_url_changed(self):
        job = make_job("1")
        existing = {
            "id:1": {**job, "download_status": "success",
                     "url": "https://other.example.com/old",
                     "description_text": "old text", "content_hash": "abc"},
        }
        opener = make_opener({"https://example.com/job/1": FakeResponse(SAMPLE_HTML.encode())})
        with tempfile.TemporaryDirectory() as tmp:
            merged = self._run_phase([job], existing, tmp, opener=opener)
        self.assertEqual(merged["id:1"]["download_status"], "success")

    def test_refresh_forces_redownload(self):
        job = make_job("1")
        existing = {
            "id:1": {**job, "download_status": "success",
                     "description_text": "old", "content_hash": "abc"},
        }
        opener = make_opener({"https://example.com/job/1": FakeResponse(SAMPLE_HTML.encode())})
        with tempfile.TemporaryDirectory() as tmp:
            merged = self._run_phase([job], existing, tmp, refresh=True, opener=opener)
        self.assertEqual(merged["id:1"]["download_status"], "success")
        self.assertIn("reside in the United States", merged["id:1"]["description_text"])

    def test_failed_redownload_keeps_previous_success(self):
        job = make_job("1")
        existing = {
            "id:1": {**job, "download_status": "success",
                     "download_cache_version": downloader.DOWNLOAD_CACHE_VERSION,
                     "description_text": "previous good description text",
                     "content_hash": "abc", "final_url": job["url"]},
        }
        opener = make_opener({
            "https://example.com/job/1": urllib.error.URLError("network down")
        })
        with patch.object(http.time, "sleep"), patch.object(http.random, "uniform", lambda a, b: 0):
            with tempfile.TemporaryDirectory() as tmp:
                merged = self._run_phase([job], existing, tmp, opener=opener)
        self.assertEqual(merged["id:1"]["download_status"], "cached")
        self.assertEqual(merged["id:1"]["description_text"],
                         "previous good description text")

    def test_content_hash_changes_with_text(self):
        h1 = sha256_text("description one")
        h2 = sha256_text("description two")
        self.assertNotEqual(h1, h2)

    def test_permanent_failure_skipped_on_next_run(self):
        """403/404 failures recorded on a previous run are not re-fetched."""
        job = make_job("1")
        opener = make_opener({
            "https://example.com/job/1": urllib.error.HTTPError(
                "https://example.com/job/1", 403, "Forbidden", {}, None)
        })
        with tempfile.TemporaryDirectory() as tmp:
            first = self._run_phase([job], {}, tmp, opener=opener)
            self.assertEqual(first["id:1"]["download_status"], "failed")
            self.assertEqual(first["id:1"]["error_kind"], "http_403")

            calls = []

            def counting_opener(request, timeout=None):
                calls.append(request.full_url)
                return FakeResponse(SAMPLE_HTML.encode())

            existing = {k: dict(v) for k, v in first.items()}
            second = self._run_phase([job], existing, tmp, opener=counting_opener)

        self.assertEqual(second["id:1"]["download_status"], "failed")
        self.assertEqual(second["id:1"]["error_kind"], "http_403")
        self.assertTrue(second["id:1"].get("cache_hit"))
        self.assertIn("permanent failure", second["id:1"].get("note", ""))
        self.assertEqual(calls, [])  # no HTTP request was made

    def test_temporary_failure_retried_on_next_run(self):
        """429/timeouts/network errors are retried on later runs."""
        job = make_job("1")
        opener = make_opener({
            "https://example.com/job/1": urllib.error.URLError("network down")
        })
        with tempfile.TemporaryDirectory() as tmp:
            first = self._run_phase([job], {}, tmp, opener=opener)
            self.assertEqual(first["id:1"]["error_kind"], "network")

            calls = []

            def counting_opener(request, timeout=None):
                calls.append(request.full_url)
                return FakeResponse(SAMPLE_HTML.encode())

            existing = {k: dict(v) for k, v in first.items()}
            second = self._run_phase([job], existing, tmp, opener=counting_opener)

        self.assertEqual(second["id:1"]["download_status"], "success")
        self.assertEqual(len(calls), 1)

    def test_refresh_retries_permanent_failure(self):
        job = make_job("1")
        existing = {
            "id:1": {**job, "download_status": "failed", "error_kind": "http_403",
                     "url": job["url"]},
        }
        opener = make_opener({"https://example.com/job/1": FakeResponse(SAMPLE_HTML.encode())})
        with tempfile.TemporaryDirectory() as tmp:
            merged = self._run_phase([job], existing, tmp, refresh=True,
                                     opener=opener)
        self.assertEqual(merged["id:1"]["download_status"], "success")

    def test_permanent_failure_kept_when_refreshed_and_still_failing(self):
        """Even after --refresh, a fresh permanent failure updates the record."""
        job = make_job("1")
        opener = make_opener({
            "https://example.com/job/1": urllib.error.HTTPError(
                "https://example.com/job/1", 404, "Not Found", {}, None)
        })
        with tempfile.TemporaryDirectory() as tmp:
            merged = self._run_phase([job], {}, tmp, refresh=True, opener=opener)
        self.assertEqual(merged["id:1"]["download_status"], "failed")
        self.assertEqual(merged["id:1"]["error_kind"], "http_404")

    def test_report_includes_failure_kinds(self):
        jobs = [make_job("1"),
                make_job("2", url="https://example.com/job/2")]
        opener = make_opener({
            "https://example.com/job/1": FakeResponse(SAMPLE_HTML.encode()),
            "https://example.com/job/2": urllib.error.HTTPError(
                "https://example.com/job/2", 404, "Not Found", {}, None),
        })
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "r.json"
            phase_download(jobs, workers=2, refresh=False,
                           existing_descriptions={},
                           output_path=Path(tmp) / "d.json",
                           report_path=report,
                           opener=opener, progress=lambda msg: None)
            rep = json.loads(report.read_text())
        self.assertEqual(rep["success"], 1)
        self.assertEqual(rep["failed"], 1)
        self.assertEqual(rep["failures_by_kind"], {"http_404": 1})
        entry = next(j for j in rep["jobs"] if j["source_id"] == "2")
        self.assertEqual(entry["error_kind"], "http_404")
        self.assertEqual(entry["http_status"], 404)

    def test_repeated_runs_no_duplicates(self):
        jobs = [make_job("1"), make_job("2")]
        opener = make_opener({
            "https://example.com/job/1": FakeResponse(SAMPLE_HTML.encode()),
            "https://example.com/job/2": FakeResponse(SAMPLE_HTML.encode()),
        })
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "d.json"
            report = Path(tmp) / "r.json"
            first = phase_download(jobs, workers=2, refresh=False,
                                   existing_descriptions={},
                                   output_path=out, report_path=report,
                                   opener=opener, progress=lambda msg: None)
            existing = {k: v for k, v in first.items()}
            second = phase_download(jobs, workers=2, refresh=False,
                                    existing_descriptions=existing,
                                    output_path=out, report_path=report,
                                    opener=opener, progress=lambda msg: None)
            data = json.loads(out.read_text())
            self.assertEqual(data["count"], 2)
            ids = [r["source_id"] for r in data["descriptions"]]
            self.assertEqual(sorted(ids), ["1", "2"])
            rep = json.loads(report.read_text())
            self.assertEqual(rep["count"], 2)
            self.assertEqual(rep["cached"], 2)


if __name__ == "__main__":
    unittest.main()