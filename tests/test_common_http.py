"""Tests for jobhunter.common.http: the shared fetch primitive.

Mirrors the style of the downloader tests: fake openers only, no real
network. Covers retry policy, error classification, backoff, Retry-After
handling, charset decoding and per-domain throttling.
"""
import threading
import unittest
import urllib.error
from unittest.mock import patch

from evalpipeline_support import FakeResponse, SAMPLE_HTML, make_opener

from jobhunter.common import http
from jobhunter.common.http import (
    DOWNLOAD_CONNECT_TIMEOUT,
    DOWNLOAD_TOTAL_TIMEOUT,
    MAX_RETRIES,
    PERMANENT_FAILURE_KINDS,
    RETRY_AFTER_CAP,
    RETRY_BACKOFF_CAP,
    DomainThrottle,
    FetchError,
    _backoff_delay,
    _classify_http_status,
    _parse_retry_after,
    decode_response_body,
    fetch_text,
)


class _FastRetryMixin:
    """Patch sleep/jitter so retry tests stay fast and deterministic."""

    def setUp(self):
        patcher = patch.object(http.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(http.random, "uniform", lambda a, b: 0)
        patcher.start()
        self.addCleanup(patcher.stop)


class TestFetchError(unittest.TestCase):
    def test_error_carries_diagnostics(self):
        exc = FetchError("boom", url="https://x.example.com/j", kind="http_404",
                         http_status=404, retries=2, retry_after=7.0,
                         final_url="https://x.example.com/j")
        self.assertEqual(str(exc), "boom")
        self.assertEqual(exc.url, "https://x.example.com/j")
        self.assertEqual(exc.kind, "http_404")
        self.assertEqual(exc.http_status, 404)
        self.assertEqual(exc.retries, 2)
        self.assertEqual(exc.retry_after, 7.0)
        self.assertEqual(exc.final_url, "https://x.example.com/j")

    def test_error_is_runtime_error(self):
        self.assertTrue(issubclass(FetchError, RuntimeError))


class TestConstants(unittest.TestCase):
    def test_shared_constants_unchanged(self):
        self.assertEqual(DOWNLOAD_CONNECT_TIMEOUT, 15)
        self.assertEqual(DOWNLOAD_TOTAL_TIMEOUT, 45)
        self.assertEqual(MAX_RETRIES, 3)
        self.assertEqual(http.RETRY_BACKOFF_BASE, 1.0)
        self.assertEqual(RETRY_AFTER_CAP, 120.0)
        self.assertEqual(RETRY_BACKOFF_CAP, 30.0)
        self.assertEqual(http.PER_DOMAIN_WORKERS, 2)
        self.assertTrue(http.USER_AGENT.startswith("Mozilla/5.0"))
        self.assertIn("job-hunter", http.USER_AGENT)
        self.assertEqual(http.REQUEST_HEADERS["User-Agent"], http.USER_AGENT)
        self.assertEqual(http.REQUEST_HEADERS["Accept-Encoding"], "identity")

    def test_permanent_failure_kinds(self):
        self.assertEqual(
            PERMANENT_FAILURE_KINDS,
            frozenset({"http_401", "http_403", "http_404", "http_410"}),
        )
        for kind in ("http_429", "http_5xx", "timeout", "network"):
            self.assertNotIn(kind, PERMANENT_FAILURE_KINDS)


class TestClassificationAndHelpers(unittest.TestCase):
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
        from datetime import datetime, timedelta, timezone
        from email.utils import format_datetime
        when = datetime.now(timezone.utc) + timedelta(seconds=30)
        value = _parse_retry_after(format_datetime(when))
        self.assertIsNotNone(value)
        self.assertGreater(value, 25)
        self.assertLessEqual(value, 31)

    def test_backoff_delay_exponential_and_retry_after_wins(self):
        with patch.object(http.random, "uniform", lambda a, b: 0):
            self.assertEqual(_backoff_delay(0, None), 1.0)
            self.assertEqual(_backoff_delay(1, None), 2.0)
            self.assertEqual(_backoff_delay(2, None), 4.0)
            # Backoff is capped.
            self.assertLessEqual(_backoff_delay(20, None), RETRY_BACKOFF_CAP)
        # Explicit Retry-After wins over the computed backoff.
        self.assertEqual(_backoff_delay(0, 42.0), 42.0)


class TestDecodeResponseBody(unittest.TestCase):
    def test_content_type_charset_wins(self):
        body = "<html>caf\u00e9</html>".encode("iso-8859-1")
        self.assertEqual(decode_response_body(body, "text/html; charset=iso-8859-1"),
                         "<html>caf\u00e9</html>")

    def test_html_meta_charset_fallback(self):
        body = b'<html><head><meta charset="iso-8859-1"></head><body>caf\xe9</body></html>'
        self.assertIn("caf\u00e9", decode_response_body(body, ""))

    def test_unknown_charset_falls_back_to_utf8_replace(self):
        body = b"<html>\xff\xfe bad</html>"
        text = decode_response_body(body, "text/html; charset=not-a-real-charset")
        self.assertIsInstance(text, str)  # no exception: replacement chars

    def test_default_utf8(self):
        self.assertEqual(decode_response_body("<html>caf\u00e9</html>".encode(), ""),
                         "<html>caf\u00e9</html>")


class TestFetchTextRetries(_FastRetryMixin, unittest.TestCase):
    def test_success_returns_text(self):
        opener = make_opener({"https://example.com/job/1": FakeResponse(SAMPLE_HTML.encode())})
        text = fetch_text("https://example.com/job/1", opener=opener)
        self.assertIn("Senior Engineer", text)

    def test_429_retried_then_succeeds(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            if len(calls) == 1:
                raise urllib.error.HTTPError(
                    request.full_url, 429, "Too Many Requests",
                    {"Retry-After": "7"}, None)
            return FakeResponse(SAMPLE_HTML.encode())

        text = fetch_text("https://example.com/job/1", opener=opener)
        self.assertIn("Senior Engineer", text)
        self.assertEqual(len(calls), 2)

    def test_429_exhausts_retries(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            raise urllib.error.HTTPError(
                request.full_url, 429, "Too Many Requests", {}, None)

        with self.assertRaises(FetchError) as ctx:
            fetch_text("https://example.com/job/1", opener=opener)
        exc = ctx.exception
        self.assertEqual(exc.kind, "http_429")
        self.assertEqual(exc.http_status, 429)
        self.assertEqual(exc.retries, MAX_RETRIES)
        self.assertEqual(len(calls), MAX_RETRIES + 1)

    def test_5xx_retried(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, 500, "ISE", {}, None)

        with self.assertRaises(FetchError) as ctx:
            fetch_text("https://example.com/job/1", opener=opener)
        self.assertEqual(ctx.exception.kind, "http_5xx")
        self.assertEqual(ctx.exception.retries, MAX_RETRIES)

    def test_permanent_status_not_retried(self):
        for status, kind in ((401, "http_401"), (403, "http_403"),
                             (404, "http_404"), (410, "http_410")):
            calls = []

            def opener(request, timeout=None):
                calls.append(request.full_url)
                raise urllib.error.HTTPError(request.full_url, status, "No", {}, None)

            with self.assertRaises(FetchError) as ctx:
                fetch_text("https://example.com/job/1", opener=opener)
            self.assertEqual(ctx.exception.kind, kind)
            self.assertEqual(ctx.exception.http_status, status)
            self.assertEqual(ctx.exception.retries, 0)
            self.assertEqual(len(calls), 1)

    def test_timeout_retried_then_reported(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            raise TimeoutError("timed out")

        with self.assertRaises(FetchError) as ctx:
            fetch_text("https://example.com/job/1", opener=opener)
        self.assertEqual(ctx.exception.kind, "timeout")
        self.assertEqual(ctx.exception.retries, MAX_RETRIES)
        self.assertEqual(len(calls), MAX_RETRIES + 1)

    def test_network_error_retried_and_reported(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            raise urllib.error.URLError("dns failure")

        with self.assertRaises(FetchError) as ctx:
            fetch_text("https://example.com/job/1", opener=opener)
        self.assertEqual(ctx.exception.kind, "network")
        self.assertIn("URLError", str(ctx.exception))
        self.assertEqual(ctx.exception.retries, MAX_RETRIES)

    def test_invalid_url_not_fetched(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            return FakeResponse(SAMPLE_HTML.encode())

        with self.assertRaises(FetchError) as ctx:
            fetch_text("not a url", opener=opener)
        self.assertEqual(ctx.exception.kind, "invalid_url")
        self.assertEqual(calls, [])

    def test_error_message_includes_url_attempts_and_cause(self):
        def opener(request, timeout=None):
            raise urllib.error.URLError("dns failure")

        with self.assertRaises(FetchError) as ctx:
            fetch_text("https://example.com/job/1", opener=opener)
        message = str(ctx.exception)
        self.assertIn("https://example.com/job/1", message)
        self.assertIn("attempt", message)
        self.assertIn("dns failure", message)


class TestFetchTextHeadersAndMetadata(unittest.TestCase):
    def test_browser_style_headers_sent(self):
        captured = {}

        def opener(request, timeout=None):
            captured.update(dict(request.headers))
            return FakeResponse(SAMPLE_HTML.encode())

        fetch_text("https://example.com/job/1", opener=opener)
        # urllib normalizes header capitalization (Accept-language).
        headers_lower = {k.lower(): v for k, v in captured.items()}
        self.assertTrue(headers_lower.get("user-agent", "").startswith("Mozilla/5.0"))
        self.assertIn("accept-language", headers_lower)
        self.assertEqual(headers_lower.get("accept-encoding"), "identity")

    def test_per_call_header_override(self):
        captured = {}

        def opener(request, timeout=None):
            captured.update(dict(request.headers))
            return FakeResponse(SAMPLE_HTML.encode())

        fetch_text("https://example.com/job/1", opener=opener,
                   headers={"User-Agent": "custom-agent/1.0"})
        # urllib normalizes header capitalization (User-agent).
        headers_lower = {k.lower(): v for k, v in captured.items()}
        self.assertEqual(headers_lower.get("user-agent"), "custom-agent/1.0")


class TestFetchTextRetryAfterAndDeadline(_FastRetryMixin, unittest.TestCase):
    def test_retry_after_wins_over_backoff_on_429(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            if len(calls) == 1:
                raise urllib.error.HTTPError(
                    request.full_url, 429, "Too Many Requests",
                    {"Retry-After": "9"}, None)
            return FakeResponse(SAMPLE_HTML.encode())

        with patch.object(http, "_backoff_delay", wraps=_backoff_delay) as spy:
            fetch_text("https://example.com/job/1", opener=opener)
        # The parsed Retry-After (9s) wins over the exponential backoff.
        self.assertTrue(any(call.args[1] == 9.0 for call in spy.call_args_list))
        self.assertEqual(len(calls), 2)

    def test_total_timeout_shrinks_read_timeout(self):
        timeouts = []

        def opener(request, timeout=None):
            timeouts.append(timeout)
            raise TimeoutError("timed out")

        with self.assertRaises(FetchError):
            fetch_text("https://example.com/job/1", timeout=DOWNLOAD_CONNECT_TIMEOUT,
                       total_timeout=1, opener=opener)
        # First read uses the full timeout; later reads shrink to >= 1s floor.
        self.assertGreaterEqual(timeouts[0], 1.0)
        self.assertLessEqual(timeouts[-1], timeouts[0])
        self.assertTrue(all(t >= 1.0 for t in timeouts))


class TestDomainThrottle(unittest.TestCase):
    def test_min_interval_enforced(self):
        throttle = DomainThrottle(min_interval=0.05)
        start = http.time.monotonic()
        for _ in range(2):
            throttle.acquire("example.com")
            throttle.release("example.com")
        elapsed = http.time.monotonic() - start
        self.assertGreaterEqual(elapsed, 0.05)

    def test_domains_are_independent(self):
        throttle = DomainThrottle(min_interval=10.0)
        # Holding the semaphore for one domain must not block another.
        throttle.acquire("a.example.com")
        throttle.acquire("b.example.com")  # would hang if domains were shared
        throttle.release("a.example.com")
        throttle.release("b.example.com")

    def test_concurrency_cap_per_domain(self):
        # With max_workers_per_domain=1 only one request may be in flight;
        # the second must not acquire the throttle (and must not hang).
        throttle = DomainThrottle(max_workers_per_domain=1, min_interval=0.0)
        acquired = threading.Event()
        release = threading.Event()

        def first():
            throttle.acquire("example.com")
            acquired.set()
            release.wait(timeout=2)
            throttle.release("example.com")

        def second():
            # Must not reach this acquire before the first one releases.
            throttle.acquire("example.com")
            throttle.release("example.com")

        t1 = threading.Thread(target=first)
        t2 = threading.Thread(target=second)
        t1.start()
        self.assertTrue(acquired.wait(timeout=2))
        t2.start()
        t2.join(timeout=0.3)
        self.assertTrue(t2.is_alive())  # still blocked on the semaphore
        release.set()
        t1.join(timeout=2)
        t2.join(timeout=2)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())

    def test_fetch_uses_throttle_per_domain(self):
        throttle = DomainThrottle(min_interval=0.05)
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            return FakeResponse(SAMPLE_HTML.encode())

        fetch_text("https://example.com/1", throttle=throttle, opener=opener)
        fetch_text("https://example.com/2", throttle=throttle, opener=opener)
        fetch_text("https://other.example.com/1", throttle=throttle, opener=opener)
        self.assertEqual(len(calls), 3)


class TestFetchTextCharset(unittest.TestCase):
    def test_charset_decoded(self):
        body = "<html><body>caf\u00e9</body></html>".encode("iso-8859-1")
        opener = make_opener({
            "https://example.com/job/1": FakeResponse(body, content_type="text/html; charset=iso-8859-1"),
        })
        text = fetch_text("https://example.com/job/1", opener=opener)
        self.assertIn("caf\u00e9", text)


if __name__ == "__main__":
    unittest.main()
