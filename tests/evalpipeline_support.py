"""Shared helpers for the split stage-2 evaluator tests (test_eval_*.py).

Mirrors the helpers that lived at the top of the original
tests/test_evaluate_job_locations.py. All HTTP and AI interactions remain
mocked; no real external requests are made.

The package under test is imported through the installed ``jobhunter``
package: the modules are reached as ``jobhunter.evalpipeline.*``.
"""
import http.client
import threading
import urllib.error
from pathlib import Path

# Re-exported for tests that assert the http.client.HTTPException contract.
HTTPException = http.client.HTTPException

ROOT = Path(__file__).resolve().parents[1]

from jobhunter.common import http as common_http
from jobhunter.common import json_io
from jobhunter.common.jobs import job_key
from jobhunter.common.json_io import load_json, sha256_text, write_json
from jobhunter.common.http import (
    MAX_RETRIES,
    PERMANENT_FAILURE_KINDS,
    RETRY_AFTER_CAP,
    RETRY_BACKOFF_CAP,
    DomainThrottle,
    _backoff_delay,
    _classify_http_status,
    _parse_retry_after,
)
from jobhunter.evalpipeline import ai as ai_mod
from jobhunter.evalpipeline import config as config_mod
from jobhunter.evalpipeline import downloader
from jobhunter.evalpipeline import evaluate as evaluate_mod
from jobhunter.evalpipeline import export as export_mod
from jobhunter.evalpipeline import extractor
from jobhunter.evalpipeline.ai import AIError, AI_TIMEOUT, AIClient, extract_json_object, validate_ai_response
from jobhunter.evalpipeline.browser import find_browser_binary, render_with_headless_browser
from jobhunter.evalpipeline.config import (
    AIConfigError,
    AI_MAX_RETRIES,
    AI_MAX_TOKENS,
    AI_TEMPERATURE,
    DEFAULT_LANGUAGES,
    load_candidate_profile,
    load_location_preferences,
    preferences_explanation,
    profile_explanation,
    resolve_ai_config,
)
from jobhunter.evalpipeline.downloader import (
    download_job,
    download_url,
    phase_download,
)
from jobhunter.evalpipeline.evaluate import PROMPT_VERSION, evaluate_one, phase_evaluate
from jobhunter.evalpipeline.export import export_decisions
from jobhunter.evalpipeline.extractor import ExtractionError, extract_description
from jobhunter.evalpipeline.report import write_html_report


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
    """Build a valid combined AI response (location + language + profile_fit).

    The three sub-decisions all equal ``decision`` so the deterministic
    combination rule reproduces it.
    """
    types = restriction_types or (["residency"] if decision == "incompatible" else [])
    evidence = []
    if evidence_quote:
        evidence = [{"quote": evidence_quote, "interpretation": "test"}]
    sub = {
        "decision": decision,
        "reasoning": "test reasoning",
        "configuration_match": "test config match",
        "evidence": evidence,
        "confidence": 0.9,
    }
    return {
        "decision": decision,
        "location": {
            **sub,
            "has_location_restriction": decision == "incompatible",
            "restriction_types": types,
            "restricted_locations": ["United States"] if decision == "incompatible" else [],
            "allowed_locations": [],
        },
        "language": {
            **sub,
            "required_languages": [],
            "conflicting_languages": [],
        },
        "profile_fit": {
            **sub,
            "matching_aspects": [],
            "conflicting_aspects": [],
        },
        "reasoning": "test combined reasoning",
        "confidence": 0.9,
    }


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