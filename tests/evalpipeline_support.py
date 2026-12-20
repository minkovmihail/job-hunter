"""Shared helpers for the split stage-2 evaluator tests (test_eval_*.py).

Mirrors the helpers that lived at the top of the original
tests/test_evaluate_job_locations.py. All HTTP and AI interactions remain
mocked; no real external requests are made.

The package under test is imported the same way the thin CLI script imports
it: the repo root goes on sys.path and the modules are reached as
``src.evalpipeline.*`` (namespace packages; no src/__init__.py).
"""
import sys
import threading
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.evalpipeline import ai as ai_mod
from src.evalpipeline import config as config_mod
from src.evalpipeline import downloader
from src.evalpipeline import evaluate as evaluate_mod
from src.evalpipeline import export as export_mod
from src.evalpipeline import extractor
from src.evalpipeline import utils
from src.evalpipeline.ai import AIError, AI_TIMEOUT, AIClient, extract_json_object, validate_ai_response
from src.evalpipeline.browser import find_browser_binary, render_with_headless_browser
from src.evalpipeline.config import (
    AIConfigError,
    AI_MAX_RETRIES,
    AI_MAX_TOKENS,
    AI_TEMPERATURE,
    load_location_preferences,
    preferences_explanation,
    resolve_ai_config,
)
from src.evalpipeline.downloader import (
    MAX_RETRIES,
    PERMANENT_FAILURE_KINDS,
    RETRY_AFTER_CAP,
    RETRY_BACKOFF_CAP,
    DomainThrottle,
    HTTPException,
    _backoff_delay,
    _classify_http_status,
    _parse_retry_after,
    download_job,
    download_url,
    phase_download,
)
from src.evalpipeline.evaluate import PROMPT_VERSION, evaluate_one, phase_evaluate
from src.evalpipeline.export import export_decisions
from src.evalpipeline.extractor import ExtractionError, extract_description
from src.evalpipeline.utils import job_key, load_json, sha256_text, write_json_atomic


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