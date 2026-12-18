"""
Tests for the second-stage location evaluator (scripts/evaluate_job_locations.py).

All HTTP and AI interactions are mocked; no real external requests are made.

Covers:
- Shortlist reading
- Concurrent downloading
- Description extraction (containers, JSON-LD, headings/lists)
- URL redirects
- Download failures (HTTP errors, timeouts, invalid URLs, non-HTML)
- Empty descriptions
- Cache reuse and content-hash changes
- Configuration hash changes
- Sequential AI evaluation
- Structured AI response validation
- Residency / employment-country / work-authorization / remote-region / timezone detection
- Headquarters mentions not mistaken for restrictions
- Ambiguous restrictions classified as uncertain
- Evidence quotations validated against the description
- AI failures not classified as compatible
- JSON exports
- Repeated runs without duplicates
"""
import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import importlib.util

_SPEC = importlib.util.spec_from_file_location(
    "evaluate_job_locations", ROOT / "scripts" / "evaluate_job_locations.py"
)
elj = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(elj)


# ---------------------------------------------------------------------------
# Helpers: fake HTTP
# ---------------------------------------------------------------------------

class FakeResponse:
    """Mimics the object returned by urllib.request.urlopen."""

    def __init__(self, body: bytes, status: int = 200,
                 content_type: str = "text/html; charset=utf-8",
                 final_url: str = "https://example.com/job"):
        self._body = body
        self.status = status
        self.headers = {"Content-Type": content_type}
        self._final_url = final_url

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def geturl(self):
        return self._final_url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def make_opener(responses_by_url):
    """Build a fake opener mapping URL -> FakeResponse or Exception."""

    def opener(request, timeout=None):
        url = request.full_url
        entry = responses_by_url.get(url)
        if entry is None:
            raise urllib.error.URLError(f"no mock for {url}")
        if isinstance(entry, Exception):
            raise entry
        return entry

    return opener


def make_job(source_id="1", title="Test Job", company="Acme",
             url="https://example.com/job/1", location="Remote - Global"):
    return {
        "source": "remotejobdaily",
        "source_id": source_id,
        "title": title,
        "company": company,
        "url": url,
        "location": location,
        "category": "Software Engineering",
        "regions": ["Worldwide"],
        "posted_at": "2026-12-17T06:10",
        "working_hour_regions": [],
    }


SAMPLE_HTML = """<html><head><title>Senior Engineer | Acme</title></head>
<body>
<nav>Home Jobs About Contact</nav>
<div class="job-description">
<h1>Senior Engineer</h1>
<p>We are hiring a senior engineer to join our distributed platform team.</p>
<p>Applicants must currently reside in the United States.</p>
<ul><li>5+ years of experience</li><li>Strong Python skills</li></ul>
</div>
<footer>Cookie notice. We use cookies.</footer>
</body></html>"""


def valid_ai_response(decision="compatible", evidence_quote=None,
                      description="", restriction_types=None):
    types = restriction_types or (["residency"] if decision == "incompatible" else [])
    resp = {
        "decision": decision,
        "has_location_restriction": decision == "incompatible",
        "restriction_types": types,
        "restricted_locations": ["United States"] if decision == "incompatible" else [],
        "allowed_locations": [],
        "reasoning": "test reasoning",
        "evidence": [],
        "configuration_match": "test config match",
        "confidence": 0.9,
    }
    if evidence_quote:
        resp["evidence"] = [{"quote": evidence_quote, "interpretation": "test"}]
    return resp


class FakeAI:
    """Stand-in for AIClient; records call order to prove sequential use."""

    def __init__(self, responses):
        # responses: list of strings or Exceptions, consumed in order.
        self.responses = list(responses)
        self.calls = []
        self.concurrent = 0
        self.max_concurrent = 0
        self._lock = threading.Lock()

    def chat(self, system, user, max_tokens=None):
        with self._lock:
            self.concurrent += 1
            self.max_concurrent = max(self.max_concurrent, self.concurrent)
        try:
            self.calls.append((system, user))
            item = self.responses.pop(0) if self.responses else "{}"
            if isinstance(item, Exception):
                raise item
            return item
        finally:
            with self._lock:
                self.concurrent -= 1


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestShortlistReading(unittest.TestCase):
    def test_load_shortlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shortlist.json"
            jobs = [make_job("1"), make_job("2")]
            path.write_text(json.dumps({
                "source": "remotejobdaily", "generated_at": "now",
                "count": 2, "jobs": jobs,
            }))
            data = elj.load_json(path)
            self.assertIsInstance(data, dict)
            self.assertEqual(len(data["jobs"]), 2)
            self.assertEqual(data["jobs"][0]["source_id"], "1")

    def test_missing_shortlist(self):
        self.assertIsNone(elj.load_json(Path("/nonexistent/shortlist.json")))

    def test_job_key_source_id_and_url_fallback(self):
        job = make_job("42")
        self.assertEqual(elj.job_key(job), "id:42")
        no_id = make_job(source_id=None)
        self.assertEqual(elj.job_key(no_id), f"url:{no_id['url']}")

    def test_job_key_url_fallback_normalized(self):
        job = make_job(source_id=None, url="https://x.com/j/1/")
        self.assertEqual(elj.job_key(job), "url:https://x.com/j/1")


class TestDescriptionExtraction(unittest.TestCase):
    def test_extracts_container_paragraphs_and_lists(self):
        text, method = elj.extract_description(SAMPLE_HTML)
        self.assertIn("distributed platform team", text)
        self.assertIn("Applicants must currently reside in the United States.", text)
        self.assertIn("5+ years of experience", text)
        self.assertNotIn("Home Jobs About", text)  # nav removed
        self.assertNotIn("Cookie notice", text)  # footer removed

    def test_json_ld_job_posting(self):
        html = ('<html><body><script type="application/ld+json">'
                '{"@type":"JobPosting","description":"Fully remote, open worldwide, '
                'we hire candidates from any country on the planet."}'
                '</script></body></html>')
        text, method = elj.extract_description(html)
        self.assertEqual(method, "json-ld")
        self.assertIn("open worldwide", text)

    def test_empty_description_raises(self):
        with self.assertRaises(ValueError):
            elj.extract_description("")
        with self.assertRaises(ValueError):
            elj.extract_description("<html><body></body></html>")

    def test_cookie_notice_only_rejected(self):
        html = ('<html><body><div id="cookie-consent">We use cookies. '
                'Please accept our cookie policy to continue browsing this site.'
                '</div></body></html>')
        with self.assertRaises(ValueError):
            elj.extract_description(html)

    def test_navigation_only_rejected(self):
        html = ('<html><body><nav>Home Jobs About</nav>'
                '<footer>Terms Privacy Careers</footer></body></html>')
        with self.assertRaises(ValueError):
            elj.extract_description(html)

    def test_headings_and_lists_preserved(self):
        html = ('<html><body><div class="job-description">'
                '<h2>Responsibilities</h2><ul><li>Build things</li>'
                '<li>Ship things</li></ul><p>Great benefits and a strong team '
                'await successful applicants for this senior role.</p>'
                '</div></body></html>')
        text, _ = elj.extract_description(html)
        self.assertIn("## Responsibilities", text)
        self.assertIn("- Build things", text)
        self.assertIn("- Ship things", text)


class TestDownloading(unittest.TestCase):
    def setUp(self):
        self.throttle = elj.DomainThrottle(min_interval=0.0)

    def test_successful_download(self):
        opener = make_opener({"https://example.com/job/1": FakeResponse(SAMPLE_HTML.encode())})
        record = elj.download_job(make_job(), self.throttle, opener=opener)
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
        record = elj.download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["final_url"], final)
        self.assertEqual(record["download_status"], "success")

    def test_http_403_reported_not_retried(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)

        record = elj.download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "failed")
        self.assertEqual(record["http_status"], 403)
        self.assertIn("403", record["download_error"])
        self.assertEqual(len(calls), 1)  # no retries on 4xx

    def test_http_404_reported(self):
        opener = make_opener({
            "https://example.com/job/1": urllib.error.HTTPError(
                "https://example.com/job/1", 404, "Not Found", {}, None)
        })
        record = elj.download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "failed")
        self.assertEqual(record["http_status"], 404)

    def test_network_failure_reported_not_raised(self):
        opener = make_opener({
            "https://example.com/job/1": urllib.error.URLError("dns failure")
        })
        # Patch sleep/backoff to keep the test fast
        with patch.object(elj.time, "sleep"), patch.object(elj.random, "uniform", lambda a, b: 0):
            record = elj.download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "failed")
        self.assertIn("URLError", record["download_error"])

    def test_timeout_reported(self):
        opener = make_opener({
            "https://example.com/job/1": TimeoutError("timed out")
        })
        with patch.object(elj.time, "sleep"), patch.object(elj.random, "uniform", lambda a, b: 0):
            record = elj.download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "failed")

    def test_invalid_url(self):
        record = elj.download_job(make_job(url="not a url"), self.throttle,
                                  opener=make_opener({}))
        self.assertEqual(record["download_status"], "failed")
        self.assertIn("invalid URL", record["download_error"])

    def test_missing_url(self):
        record = elj.download_job(make_job(url=""), self.throttle, opener=make_opener({}))
        self.assertEqual(record["download_status"], "failed")

    def test_non_html_response(self):
        opener = make_opener({
            "https://example.com/job/1": FakeResponse(
                b"%PDF-1.4 fake", content_type="application/pdf")
        })
        record = elj.download_job(make_job(), self.throttle, opener=opener)
        self.assertEqual(record["download_status"], "failed")
        self.assertIn("non-HTML", record["download_error"])

    def test_empty_description_body(self):
        opener = make_opener({
            "https://example.com/job/1": FakeResponse(b"<html><body></body></html>")
        })
        record = elj.download_job(make_job(), self.throttle, opener=opener)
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
        with patch.object(elj.time, "sleep"), patch.object(elj.random, "uniform", lambda a, b: 0):
            with tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "desc.json"
                report = Path(tmp) / "report.json"
                merged = elj.phase_download(jobs, workers=3, refresh=False,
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
            merged = elj.phase_download(
                jobs, workers=3, refresh=False, existing_descriptions={},
                output_path=Path(tmp) / "d.json", report_path=Path(tmp) / "r.json",
                opener=opener, progress=lambda msg: None)
        self.assertTrue(all(r["download_status"] == "success" for r in merged.values()))


class TestCaching(unittest.TestCase):
    def setUp(self):
        self.throttle = elj.DomainThrottle(min_interval=0.0)

    def _run_phase(self, jobs, existing, tmp, refresh=False, opener=None):
        return elj.phase_download(
            jobs, workers=2, refresh=refresh, existing_descriptions=existing,
            output_path=Path(tmp) / "d.json", report_path=Path(tmp) / "r.json",
            opener=opener or make_opener({}), progress=lambda msg: None)

    def test_cache_reuse_same_url(self):
        job = make_job("1")
        existing = {
            "id:1": {**job, "download_status": "success",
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
                     "description_text": "previous good description text",
                     "content_hash": "abc", "final_url": job["url"]},
        }
        opener = make_opener({
            "https://example.com/job/1": urllib.error.URLError("network down")
        })
        with patch.object(elj.time, "sleep"), patch.object(elj.random, "uniform", lambda a, b: 0):
            with tempfile.TemporaryDirectory() as tmp:
                merged = self._run_phase([job], existing, tmp, opener=opener)
        self.assertEqual(merged["id:1"]["download_status"], "cached")
        self.assertEqual(merged["id:1"]["description_text"],
                         "previous good description text")

    def test_content_hash_changes_with_text(self):
        h1 = elj.sha256_text("description one")
        h2 = elj.sha256_text("description two")
        self.assertNotEqual(h1, h2)

    def test_repeated_runs_no_duplicates(self):
        jobs = [make_job("1"), make_job("2")]
        opener = make_opener({
            "https://example.com/job/1": FakeResponse(SAMPLE_HTML.encode()),
            "https://example.com/job/2": FakeResponse(SAMPLE_HTML.encode()),
        })
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "d.json"
            report = Path(tmp) / "r.json"
            first = elj.phase_download(jobs, workers=2, refresh=False,
                                       existing_descriptions={},
                                       output_path=out, report_path=report,
                                       opener=opener, progress=lambda msg: None)
            existing = {k: v for k, v in first.items()}
            second = elj.phase_download(jobs, workers=2, refresh=False,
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


class TestConfigurationHash(unittest.TestCase):
    def test_prefs_from_config(self):
        config = {"locations": ["Remote", "Europe"], "regions": ["Worldwide"]}
        prefs = elj.load_location_preferences(config)
        self.assertEqual(prefs["locations"], ["Remote", "Europe"])
        self.assertEqual(prefs["regions"], ["Worldwide"])
        self.assertTrue(prefs["hash"])

    def test_config_hash_changes_when_locations_change(self):
        c1 = {"locations": ["Remote"], "regions": ["Europe"]}
        c2 = {"locations": ["Remote"], "regions": ["Worldwide"]}
        p1 = elj.load_location_preferences(c1)
        p2 = elj.load_location_preferences(c2)
        self.assertNotEqual(p1["hash"], p2["hash"])

    def test_empty_prefs_explained_not_invented(self):
        prefs = elj.load_location_preferences({"locations": [], "regions": []})
        explanation = elj.preferences_explanation(prefs)
        self.assertIn("No location preferences", explanation)

    def test_explanation_uses_configured_values(self):
        prefs = elj.load_location_preferences({"locations": ["Remote"], "regions": ["Europe"]})
        explanation = elj.preferences_explanation(prefs)
        self.assertIn("Remote", explanation)
        self.assertIn("Europe", explanation)


class TestAIResponseValidation(unittest.TestCase):
    DESC = ("We are hiring. Applicants must currently reside in the United States. "
            "Remote within Europe only.")

    def base(self, **overrides):
        resp = {
            "decision": "incompatible",
            "has_location_restriction": True,
            "restriction_types": ["residency"],
            "restricted_locations": ["United States"],
            "allowed_locations": [],
            "reasoning": "US residency required.",
            "evidence": [{"quote": "Applicants must currently reside in the United States.",
                          "interpretation": "Explicit US residency requirement."}],
            "configuration_match": "config excludes US",
            "confidence": 0.95,
        }
        resp.update(overrides)
        return resp

    def test_valid_response_passes(self):
        out = elj.validate_ai_response(self.base(), self.DESC)
        self.assertEqual(out["decision"], "incompatible")
        self.assertEqual(len(out["evidence"]), 1)

    def test_invalid_decision_rejected(self):
        with self.assertRaises(ValueError):
            elj.validate_ai_response(self.base(decision="maybe"), self.DESC)

    def test_unknown_restriction_type_rejected(self):
        with self.assertRaises(ValueError):
            elj.validate_ai_response(
                self.base(restriction_types=["vibes"]), self.DESC)

    def test_confidence_out_of_range_rejected(self):
        with self.assertRaises(ValueError):
            elj.validate_ai_response(self.base(confidence=1.5), self.DESC)
        with self.assertRaises(ValueError):
            elj.validate_ai_response(self.base(confidence=-0.1), self.DESC)

    def test_missing_fields_rejected(self):
        with self.assertRaises(ValueError):
            elj.validate_ai_response({"decision": "compatible"}, self.DESC)

    def test_fabricated_evidence_discarded(self):
        resp = self.base(evidence=[
            {"quote": "Candidates must live in Canada.", "interpretation": "x"}
        ])
        out = elj.validate_ai_response(resp, self.DESC)
        self.assertEqual(out["evidence"], [])

    def test_whitespace_varied_evidence_accepted(self):
        resp = self.base(evidence=[
            {"quote": "Applicants must currently reside in the  United States.",
             "interpretation": "x"}
        ])
        out = elj.validate_ai_response(resp, self.DESC)
        self.assertEqual(len(out["evidence"]), 1)

    def test_compatible_with_restriction_downgraded_to_uncertain(self):
        resp = self.base(decision="compatible")
        out = elj.validate_ai_response(resp, self.DESC)
        self.assertEqual(out["decision"], "uncertain")

    def test_extract_json_object_with_fences_and_prose(self):
        raw = 'Sure! Here is the result:\n```json\n{"decision": "compatible"}\n```\nDone.'
        obj = elj.extract_json_object(raw)
        self.assertEqual(obj["decision"], "compatible")

    def test_extract_json_object_no_json_raises(self):
        with self.assertRaises(ValueError):
            elj.extract_json_object("no json here")


class TestSequentialEvaluation(unittest.TestCase):
    def setUp(self):
        self.jobs = [make_job(str(i), url=f"https://x.example.com/{i}")
                     for i in range(3)]
        self.descs = {}
        for job in self.jobs:
            self.descs[elj.job_key(job)] = {
                **job, "download_status": "success",
                "description_text": "Remote role, open worldwide.",
                "content_hash": elj.sha256_text("Remote role, open worldwide."),
            }
        self.prefs = elj.load_location_preferences(
            {"locations": ["Remote"], "regions": ["Worldwide"]})

    def test_evaluations_are_sequential(self):
        ai = FakeAI([
            json.dumps(valid_ai_response("compatible")),
            json.dumps(valid_ai_response("incompatible")),
            json.dumps(valid_ai_response("compatible")),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            elj.phase_evaluate(self.jobs, self.descs, self.prefs,
                               Path(tmp) / "ev.json", False, ai)
        self.assertEqual(len(ai.calls), 3)
        self.assertEqual(ai.max_concurrent, 1)  # never concurrent

    def test_ai_failure_not_marked_compatible(self):
        ai = FakeAI([elj.AIError("endpoint down")] * 3)
        with tempfile.TemporaryDirectory() as tmp:
            results = elj.phase_evaluate(self.jobs, self.descs, self.prefs,
                                         Path(tmp) / "ev.json", False, ai)
        for rec in results.values():
            self.assertEqual(rec["status"], "error")
            self.assertNotEqual(rec.get("decision"), "compatible")
            self.assertIn("error", rec)

    def test_malformed_json_retried_then_error(self):
        ai = FakeAI(["not json at all", "still not json"])
        with tempfile.TemporaryDirectory() as tmp:
            results = elj.phase_evaluate(self.jobs[:1], self.descs, self.prefs,
                                         Path(tmp) / "ev.json", False, ai)
        rec = results[elj.job_key(self.jobs[0])]
        self.assertEqual(rec["status"], "error")
        self.assertEqual(len(ai.calls), 2)  # one controlled retry

    def test_malformed_json_recovered_on_retry(self):
        ai = FakeAI(["broken", json.dumps(valid_ai_response("compatible"))])
        with tempfile.TemporaryDirectory() as tmp:
            results = elj.phase_evaluate(self.jobs[:1], self.descs, self.prefs,
                                         Path(tmp) / "ev.json", False, ai)
        rec = results[elj.job_key(self.jobs[0])]
        self.assertEqual(rec["status"], "evaluated")
        self.assertEqual(rec["decision"], "compatible")

    def test_evaluations_file_written(self):
        ai = FakeAI([json.dumps(valid_ai_response("compatible"))] * 3)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ev.json"
            elj.phase_evaluate(self.jobs, self.descs, self.prefs, path, False, ai)
            data = json.loads(path.read_text())
        self.assertEqual(data["count"], 3)
        self.assertEqual(len(data["evaluations"]), 3)

    def test_repeated_runs_no_duplicate_evaluations(self):
        ai = FakeAI([json.dumps(valid_ai_response("compatible"))] * 3)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ev.json"
            first = elj.phase_evaluate(self.jobs, self.descs, self.prefs,
                                       path, False, ai)
            # Second run: everything cached, no AI calls
            second = elj.phase_evaluate(self.jobs, self.descs, self.prefs,
                                        path, False, ai)
            data = json.loads(path.read_text())
        self.assertEqual(len(data["evaluations"]), 3)
        self.assertTrue(all(r.get("cache_hit") for r in second.values()))

    def test_reevaluate_forces_new_calls(self):
        ai = FakeAI([json.dumps(valid_ai_response("compatible"))] * 3)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ev.json"
            elj.phase_evaluate(self.jobs, self.descs, self.prefs, path, False, ai)
            first_call_count = len(ai.calls)
            ai.responses = [json.dumps(valid_ai_response("compatible"))] * 3
            elj.phase_evaluate(self.jobs, self.descs, self.prefs, path, True, ai)
        self.assertEqual(len(ai.calls), first_call_count + 3)

    def test_config_hash_change_triggers_reevaluation(self):
        ai = FakeAI([json.dumps(valid_ai_response("compatible"))] * 3)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ev.json"
            elj.phase_evaluate(self.jobs, self.descs, self.prefs, path, False, ai)
            new_prefs = elj.load_location_preferences(
                {"locations": ["Remote"], "regions": ["Europe"]})
            self.assertNotEqual(new_prefs["hash"], self.prefs["hash"])
            elj.phase_evaluate(self.jobs, self.descs, new_prefs, path, False, ai)
            data = json.loads(path.read_text())
        self.assertTrue(all(r["config_hash"] == new_prefs["hash"]
                            for r in data["evaluations"]))

    def test_jobs_without_description_go_to_review(self):
        ai = FakeAI([])
        jobs = [make_job("9"), make_job("10")]
        with tempfile.TemporaryDirectory() as tmp:
            results = elj.phase_evaluate(jobs, {}, self.prefs,
                                         Path(tmp) / "ev.json", False, ai)
        self.assertEqual(len(ai.calls), 0)
        for rec in results.values():
            self.assertEqual(rec["status"], "no_description")


class TestRestrictionScenarios(unittest.TestCase):
    """Scenario tests: prompt content and end-to-end validation behavior for
    the restriction categories. The AI client is mocked; these verify the
    pipeline passes the right context and validates the structured output."""

    def setUp(self):
        self.prefs = elj.load_location_preferences({
            "locations": ["Remote", "International", "Anywhere"],
            "regions": ["Europe", "Worldwide"],
        })

    def _evaluate(self, description, ai_response):
        job = make_job()
        ai = FakeAI([json.dumps(ai_response)])
        with tempfile.TemporaryDirectory() as tmp:
            results = elj.phase_evaluate(
                [job],
                {elj.job_key(job): {**job, "download_status": "success",
                                    "description_text": description,
                                    "content_hash": elj.sha256_text(description)}},
                self.prefs, Path(tmp) / "ev.json", False, ai)
        return results[elj.job_key(job)], ai

    def test_prompt_includes_preferences_and_metadata(self):
        desc = "Applicants must currently reside in the United States."
        rec, ai = self._evaluate(desc, valid_ai_response("incompatible",
                                                         "Applicants must currently reside in the United States.",
                                                         desc))
        system, user = ai.calls[0]
        self.assertIn("United States", user)  # description passed
        self.assertIn("Anywhere", user)  # configured location passed
        self.assertIn("Europe", user)  # configured region passed
        self.assertIn("Test Job", user)  # title passed
        self.assertIn("Acme", user)  # employer passed
        self.assertIn("location", system.lower())

    def test_residency_restriction(self):
        desc = "Remote position. Applicants must currently reside in the United States."
        rec, _ = self._evaluate(desc, valid_ai_response(
            "incompatible", "Applicants must currently reside in the United States.", desc))
        self.assertEqual(rec["decision"], "incompatible")
        self.assertIn("residency", rec["restriction_types"])

    def test_employment_country_restriction(self):
        desc = ("We can only employ candidates in countries where we have a "
                "registered entity: the United States and Canada only.")
        rec, _ = self._evaluate(desc, valid_ai_response(
            "incompatible",
            "We can only employ candidates in countries where we have a registered entity",
            desc, restriction_types=["employment_country"]))
        self.assertEqual(rec["decision"], "incompatible")
        self.assertIn("employment_country", rec["restriction_types"])

    def test_work_authorization_restriction(self):
        desc = ("Candidates must be legally authorized to work in Germany. "
                "Visa sponsorship is unavailable.")
        rec, _ = self._evaluate(desc, valid_ai_response(
            "incompatible",
            "Candidates must be legally authorized to work in Germany.", desc,
            restriction_types=["work_authorization"]))
        self.assertEqual(rec["decision"], "incompatible")
        self.assertIn("work_authorization", rec["restriction_types"])

    def test_remote_region_restriction(self):
        desc = "This remote role is available within Europe only."
        rec, _ = self._evaluate(desc, valid_ai_response(
            "incompatible", "This remote role is available within Europe only.", desc,
            restriction_types=["remote_work_region"]))
        self.assertEqual(rec["decision"], "incompatible")
        self.assertIn("remote_work_region", rec["restriction_types"])

    def test_timezone_only_requirement_not_rejected(self):
        desc = "You must overlap with US Eastern business hours (9am-5pm ET)."
        rec, _ = self._evaluate(desc, valid_ai_response("compatible"))
        self.assertEqual(rec["decision"], "compatible")
        self.assertFalse(rec["has_location_restriction"])

    def test_headquarters_mention_not_a_restriction(self):
        desc = ("Our headquarters are in New York. This position is fully remote "
                "and open worldwide.")
        rec, _ = self._evaluate(desc, valid_ai_response("compatible"))
        self.assertEqual(rec["decision"], "compatible")

    def test_team_location_mention_not_a_restriction(self):
        desc = "Work with our US-based engineering team from anywhere in the world."
        rec, _ = self._evaluate(desc, valid_ai_response("compatible"))
        self.assertEqual(rec["decision"], "compatible")

    def test_ambiguous_restriction_is_uncertain(self):
        desc = ("Please apply only if you can work from a location compatible with "
                "our hiring policy. Details available upon request.")
        rec, _ = self._evaluate(desc, valid_ai_response("uncertain"))
        self.assertEqual(rec["decision"], "uncertain")

    def test_empty_preferences_produce_uncertain(self):
        empty_prefs = elj.load_location_preferences({"locations": [], "regions": []})
        job = make_job()
        desc = "Fully remote, worldwide."
        ai = FakeAI([json.dumps(valid_ai_response("uncertain"))])
        with tempfile.TemporaryDirectory() as tmp:
            results = elj.phase_evaluate(
                [job],
                {elj.job_key(job): {**job, "download_status": "success",
                                    "description_text": desc,
                                    "content_hash": elj.sha256_text(desc)}},
                empty_prefs, Path(tmp) / "ev.json", False, ai)
        rec = results[elj.job_key(job)]
        self.assertEqual(rec["decision"], "uncertain")
        self.assertIn("No location preferences", ai.calls[0][1])


class TestExports(unittest.TestCase):
    def _setup(self, tmp):
        jobs = [make_job("1"), make_job("2"), make_job("3"), make_job("4")]
        descriptions = {}
        for job in jobs:
            descriptions[elj.job_key(job)] = {
                **job, "download_status": "success",
                "description_text": "Remote, worldwide.",
                "content_hash": elj.sha256_text("Remote, worldwide."),
            }
        evaluations = {
            elj.job_key(jobs[0]): {"job_key": elj.job_key(jobs[0]), "status": "evaluated",
                                   "decision": "compatible"},
            elj.job_key(jobs[1]): {"job_key": elj.job_key(jobs[1]), "status": "evaluated",
                                   "decision": "incompatible"},
            elj.job_key(jobs[2]): {"job_key": elj.job_key(jobs[2]), "status": "evaluated",
                                   "decision": "uncertain"},
            elj.job_key(jobs[3]): {"job_key": elj.job_key(jobs[3]), "status": "error",
                                   "decision": None, "error": "AI down"},
        }
        return jobs, descriptions, evaluations

    def test_export_split(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            jobs, descriptions, evaluations = self._setup(tmp)
            paths = elj.export_decisions(jobs, descriptions, evaluations, out)
            approved = json.loads(paths["approved"].read_text())
            rejected = json.loads(paths["rejected"].read_text())
            review = json.loads(paths["review"].read_text())
        self.assertEqual(approved["count"], 1)
        self.assertEqual(rejected["count"], 1)
        self.assertEqual(review["count"], 2)  # uncertain + AI error
        # Original metadata preserved
        self.assertEqual(approved["jobs"][0]["source_id"], "1")
        self.assertEqual(approved["jobs"][0]["company"], "Acme")
        # Description attached
        self.assertIn("description_text", approved["jobs"][0])
        # Review reasons present
        reasons = {r["source_id"]: r["review_reason"] for r in review["jobs"]}
        self.assertEqual(reasons["3"], "uncertain")
        self.assertEqual(reasons["4"], "AI down")

    def test_shortlist_never_modified(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            shortlist = out / "shortlist.json"
            jobs = [make_job("1")]
            shortlist.write_text(json.dumps({"jobs": jobs}))
            before = shortlist.read_text()
            elj.export_decisions(jobs, {}, {}, out)
            self.assertEqual(shortlist.read_text(), before)


class TestAIConfigResolution(unittest.TestCase):
    def test_reads_opencode_json(self):
        cfg = elj.resolve_ai_config(ROOT)
        self.assertEqual(cfg["model_ref"], "janas/qwen4-35b-a3b-gq4km")
        self.assertTrue(cfg["base_url"].startswith("http"))

    def test_missing_config_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(elj.AIConfigError):
                elj.resolve_ai_config(Path(tmp))

    def test_no_invented_key(self):
        cfg = elj.resolve_ai_config(ROOT)
        # The local endpoint needs no key; nothing should be invented.
        self.assertIsNone(cfg["api_key"])


class TestCommandLine(unittest.TestCase):
    def test_defaults(self):
        args = elj.parse_args([])
        self.assertEqual(args.workers, 8)
        self.assertFalse(args.refresh)
        self.assertFalse(args.skip_download)
        self.assertFalse(args.reevaluate)
        self.assertTrue(args.input.endswith("shortlist.json"))

    def test_overrides(self):
        args = elj.parse_args(["--workers", "12", "--refresh", "--skip-download",
                               "--reevaluate", "--input", "/tmp/in.json",
                               "--output-dir", "/tmp/out"])
        self.assertEqual(args.workers, 12)
        self.assertTrue(args.refresh)
        self.assertTrue(args.skip_download)
        self.assertTrue(args.reevaluate)
        self.assertEqual(args.input, "/tmp/in.json")
        self.assertEqual(args.output_dir, "/tmp/out")


if __name__ == "__main__":
    unittest.main()
