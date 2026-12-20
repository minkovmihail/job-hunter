#!/usr/bin/env python3
"""
Second-stage location evaluator: independent from the update_jobs.py pipeline.

Reads the existing shortlist, downloads the detailed job descriptions
concurrently (ThreadPoolExecutor), saves them, and then evaluates each
description sequentially with the AI model configured in config/llm.json.

The AI's ONLY job is to identify location / residency / employment-country /
work-authorization restrictions in the detailed description that conflict
with the configured location preferences (config/filters.json).
No CV comparison, no suitability scoring, no skill extraction.

Phases:
  1. PHASE 1 — download descriptions concurrently, save to disk.
  2. PHASE 2 — AI location evaluation, strictly sequential, one job at a time.

Never fetches RemoteJobDaily, never re-runs filtering, never modifies
shortlist.json.
"""
from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import base64
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]

PROMPT_VERSION = "loc-eval-v1"

ALLOWED_DECISIONS = ("compatible", "incompatible", "uncertain")
ALLOWED_RESTRICTION_TYPES = (
    "residency",
    "employment_country",
    "work_authorization",
    "remote_work_region",
    "timezone",
)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 "
    "job-hunter-location-evaluator/0.2 (+personal research)"
)

# Browser-style headers; the tool identifies itself honestly in the UA suffix
# instead of trying to pass as a human browser.
REQUEST_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "identity",
    "Connection": "close",
    "Upgrade-Insecure-Requests": "1",
}

# (connect timeout, total read deadline). The deadline is enforced across
# retries of a single read by passing an adjusted per-read timeout.
DOWNLOAD_CONNECT_TIMEOUT = 15
DOWNLOAD_TOTAL_TIMEOUT = 45
MAX_RETRIES = 3  # retries on TOP of the first attempt, for temporary errors only
RETRY_BACKOFF_BASE = 1.0  # seconds; exponential base, jittered per attempt
RETRY_BACKOFF_CAP = 30.0
RETRY_AFTER_CAP = 120.0  # never wait longer than this for a Retry-After header
PER_DOMAIN_WORKERS = 2
MAX_DESCRIPTION_CHARS = 60000
MIN_DESCRIPTION_CHARS = 40

# Last-resort headless-browser fallback (see render_with_headless_browser).
# Disabled by default: it is slow and only worth it for JS-rendered pages.
BROWSER_RENDER_TIMEOUT = 60
BROWSER_RENDER_ENABLED = os.environ.get("JOB_HUNTER_BROWSER_RENDER", "1") != "0"

# AI runtime defaults, used only when config/llm.json does not override them.
AI_TIMEOUT = 300
AI_MAX_RETRIES = 1  # one controlled retry on malformed/failed response
AI_MAX_TOKENS = 2048
AI_TEMPERATURE = 0.0


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def write_json_atomic(path: Path, payload: Any) -> None:
    """Atomic JSON write: temp file in same directory, then rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)


def load_json(path: Path) -> Any:
    if not path.exists():
        return None
    try:
        with path.open(encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        print(f"WARNING: could not read {path}: {exc}", file=sys.stderr)
        return None


def job_key(job: dict[str, Any]) -> str:
    """Stable job identifier: source_id with URL fallback."""
    source_id = job.get("source_id")
    if source_id not in (None, ""):
        return f"id:{source_id}"
    url = str(job.get("url") or "").strip()
    if url:
        return f"url:{url.rstrip('/')}"
    return f"title:{job.get('title', '')}|{job.get('company', '')}"


# ---------------------------------------------------------------------------
# Configuration: location preferences
# ---------------------------------------------------------------------------

def load_location_preferences(config: dict[str, Any]) -> dict[str, Any]:
    """Extract location preferences from the filters config, without inventing
    any preference. Returns the raw values plus a hash for cache invalidation."""
    locations = [str(x).strip() for x in (config.get("locations") or []) if str(x).strip()]
    regions = [str(x).strip() for x in (config.get("regions") or []) if str(x).strip()]
    prefs = {"locations": locations, "regions": regions}
    prefs["hash"] = sha256_text(json.dumps(prefs, sort_keys=True))
    return prefs


def preferences_explanation(prefs: dict[str, Any]) -> str:
    """Plain-language explanation of the configured allowed locations, derived
    strictly from the configured values (never invented)."""
    parts = []
    if prefs["locations"]:
        parts.append(
            "Allowed location values (as matched against job listings): "
            + ", ".join(prefs["locations"])
        )
    if prefs["regions"]:
        parts.append("Allowed regions: " + ", ".join(prefs["regions"]))
    if not parts:
        parts.append(
            "No location preferences are configured (locations and regions are "
            "both empty), so there is nothing concrete to check the job against."
        )
    return " ".join(parts)


# ---------------------------------------------------------------------------
# AI client (OpenAI-compatible endpoint from config/llm.json)
# ---------------------------------------------------------------------------

class AIConfigError(Exception):
    pass


def resolve_ai_config(root: Path) -> dict[str, Any]:
    """Resolve the AI model/endpoint from config/llm.json.

    Runtime settings are decoupled from development settings (opencode.json):
    the evaluator reads ONLY config/llm.json. No API key is invented or
    hardcoded: when the endpoint requires one, the config names the
    environment variable that holds it (``api_key_env``).
    """
    cfg_path = root / "config" / "llm.json"
    cfg = load_json(cfg_path)
    if not isinstance(cfg, dict):
        raise AIConfigError(
            f"Could not read LLM configuration from {cfg_path}; "
            "create it with provider, model and base_url (see config/llm.json)"
        )

    provider = str(cfg.get("provider") or "").strip()
    if not provider:
        raise AIConfigError(f"'provider' is missing in {cfg_path}")

    model = str(cfg.get("model") or "").strip()
    if not model:
        raise AIConfigError(f"'model' is missing in {cfg_path}")

    base_url = str(cfg.get("base_url") or cfg.get("baseURL") or "").strip().rstrip("/")
    if not base_url:
        raise AIConfigError(
            f"'base_url' is missing in {cfg_path}; the script only supports "
            "OpenAI-compatible endpoints"
        )
    if not base_url.startswith(("http://", "https://")):
        raise AIConfigError(f"'base_url' in {cfg_path} is not an http(s) URL")

    api_key_env = cfg.get("api_key_env") or cfg.get("apiKey")
    if api_key_env is not None and not isinstance(api_key_env, str):
        raise AIConfigError(
            f"'api_key_env' in {cfg_path} must be a string or null"
        )
    api_key = os.environ.get(api_key_env) if api_key_env else None

    def _int_setting(name: str, default: int) -> int:
        value = cfg.get(name, default)
        if isinstance(value, bool) or not isinstance(value, int):
            raise AIConfigError(f"'{name}' in {cfg_path} must be an integer")
        return value

    def _float_setting(name: str, default: float) -> float:
        value = cfg.get(name, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise AIConfigError(f"'{name}' in {cfg_path} must be a number")
        return float(value)

    max_tokens = _int_setting("max_tokens", AI_MAX_TOKENS)
    if max_tokens <= 0:
        raise AIConfigError(f"'max_tokens' in {cfg_path} must be positive")
    temperature = _float_setting("temperature", AI_TEMPERATURE)
    if not (0.0 <= temperature <= 2.0):
        raise AIConfigError(f"'temperature' in {cfg_path} must be between 0 and 2")
    timeout_seconds = _float_setting("timeout_seconds", AI_TIMEOUT)
    if timeout_seconds <= 0:
        raise AIConfigError(f"'timeout_seconds' in {cfg_path} must be positive")
    max_retries = _int_setting("max_retries", AI_MAX_RETRIES)
    if max_retries < 0:
        raise AIConfigError(f"'max_retries' in {cfg_path} must be >= 0")

    return {
        "provider": provider,
        "model": model,
        "base_url": base_url,
        "api_key": api_key,
        "model_ref": f"{provider}/{model}",
        "max_tokens": max_tokens,
        "temperature": temperature,
        "timeout_seconds": timeout_seconds,
        "max_retries": max_retries,
    }


SYSTEM_PROMPT = """You are a job-description compliance analyzer. Your ONLY task is to detect location-related restrictions in a job description that may conflict with a candidate's configured location preferences.

You must NOT evaluate general job suitability, skills, salary, seniority, or anything else. You must NOT reject a job merely because a country is mentioned.

Restriction types you must look for:
- residency: the applicant must reside/live in a specific place ("must currently reside in the United States").
- employment_country: the employer can only employ people in specific countries (registered entity, approved payroll countries).
- work_authorization: the applicant must already have the right to work somewhere, or sponsorship is unavailable.
- remote_work_region: remote work is limited to a region ("Remote within Europe only", "not open to candidates outside the EEA").
- timezone: ONLY when it effectively imposes a geographical limitation (must reside in a country, must work from a specific time-zone region). A generic requirement to overlap with business hours (e.g. "overlap with US Eastern business hours") is NOT automatically a residency restriction.

Critical distinctions:
- Employer headquarters location, office locations, customer locations, and team locations are NOT restrictions on where the applicant must be. ("Our headquarters are in New York. Fully remote, open worldwide." is NOT a US restriction.)
- "Work with our US-based team" is NOT automatically a geographical restriction.
- The country where the job can be performed matters; the country where the applicant must reside matters; work-authorization requirements matter. Interpret the actual meaning, not keyword matches.

Decision rules:
- compatible: no relevant geographical restriction, or the requirements are compatible with the configured locations.
- incompatible: the description explicitly restricts applicants to locations that conflict with the configured preferences.
- uncertain: ambiguous restrictions, incomplete information, or conflicting statements that cannot be reliably resolved. Never reject on a mere mention of a country; never treat missing information as a restriction. When in doubt, prefer uncertain over a rejection.

If the configured location preferences are empty or ambiguous, return decision "uncertain" and explain why — do not invent preferences.

Return ONLY valid JSON matching this schema, with no Markdown fences and no commentary:
{
  "decision": "compatible | incompatible | uncertain",
  "has_location_restriction": true,
  "restriction_types": ["residency", "employment_country", "work_authorization", "remote_work_region", "timezone"],
  "restricted_locations": ["United States"],
  "allowed_locations": [],
  "reasoning": "short explanation",
  "evidence": [{"quote": "<exact substring of the description>", "interpretation": "<why it is a restriction>"}],
  "configuration_match": "how the restrictions relate to the configured locations",
  "confidence": 0.99
}

Rules:
- "decision" must be exactly one of: compatible, incompatible, uncertain.
- "restriction_types" may only contain: residency, employment_country, work_authorization, remote_work_region, timezone. Use only applicable types.
- Every evidence "quote" must be an EXACT verbatim substring of the job description. Never invent or paraphrase quotes.
- If no restriction is found: has_location_restriction=false, restriction_types=[], restricted_locations=[], evidence=[].
- "confidence" must be a number between 0 and 1."""


def build_user_prompt(job: dict[str, Any], prefs: dict[str, Any], description: str) -> str:
    return f"""## Configured location preferences (from config/filters.json)

Raw configuration:
{json.dumps({"locations": prefs["locations"], "regions": prefs["regions"]}, ensure_ascii=False)}

Explanation derived from the configuration:
{preferences_explanation(prefs)}

## Job metadata

- Title: {job.get("title", "")}
- Employer: {job.get("company", "")}
- Original listed location: {job.get("location", "") or "(none)"}
- Normalized regions: {json.dumps(job.get("regions") or [], ensure_ascii=False)}
- Working-hour regions: {json.dumps(job.get("working_hour_regions") or [], ensure_ascii=False)}

## Full extracted job description

<<<DESCRIPTION_START
{description}
DESCRIPTION_END>>>

Analyze the description for location-related restrictions conflicting with the configured preferences. Respond with the JSON object only."""


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract the first balanced JSON object from model output, tolerating
    stray prose or Markdown fences."""
    text = text.strip()
    # Strip Markdown fences if present
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    # Scan for a balanced {...} block
    start = text.find("{")
    if start == -1:
        raise ValueError("No JSON object found in AI response")
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                candidate = text[start:i + 1]
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
    raise ValueError("Unbalanced JSON object in AI response")


class AIError(Exception):
    pass


class AIClient:
    """Minimal OpenAI-compatible chat client using stdlib urllib.

    Endpoint, model and runtime settings come exclusively from config/llm.json
    (see resolve_ai_config).
    """

    def __init__(self, config: dict[str, Any]):
        self.config = config

    def max_retries(self) -> int:
        return self.config.get("max_retries", AI_MAX_RETRIES)

    def chat(self, system: str, user: str, max_tokens: int | None = None) -> str:
        payload = {
            "model": self.config["model"],
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens
            if max_tokens is not None
            else self.config.get("max_tokens", AI_MAX_TOKENS),
            "temperature": self.config.get("temperature", AI_TEMPERATURE),
        }
        req = urllib.request.Request(
            self.config["base_url"].rstrip("/") + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        if self.config.get("api_key"):
            req.add_header("Authorization", f"Bearer {self.config['api_key']}")
        try:
            with urllib.request.urlopen(
                req, timeout=self.config.get("timeout_seconds", AI_TIMEOUT)
            ) as resp:
                body = json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            raise AIError(f"HTTP {exc.code} from AI endpoint: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AIError(f"Network error contacting AI endpoint: {exc}") from exc

        try:
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise AIError(f"Unexpected AI response shape: {body!r:.200}") from exc
        if not isinstance(content, str) or not content.strip():
            raise AIError("AI returned empty content")
        return content


# ---------------------------------------------------------------------------
# Structured AI response validation
# ---------------------------------------------------------------------------

def validate_ai_response(raw: Any, description_text: str) -> dict[str, Any]:
    """Validate and normalize a parsed AI evaluation. Raises ValueError on
    structural problems. Evidence quotes are checked against the description."""
    if not isinstance(raw, dict):
        raise ValueError("AI response is not a JSON object")

    decision = str(raw.get("decision", "")).strip().lower()
    if decision not in ALLOWED_DECISIONS:
        raise ValueError(f"Invalid decision: {raw.get('decision')!r}")

    has_restriction = raw.get("has_location_restriction")
    if not isinstance(has_restriction, bool):
        raise ValueError("has_location_restriction must be a boolean")

    restriction_types_raw = raw.get("restriction_types") or []
    if not isinstance(restriction_types_raw, list):
        raise ValueError("restriction_types must be a list")
    restriction_types = []
    for t in restriction_types_raw:
        t = str(t).strip().lower().replace(" ", "_")
        if t not in ALLOWED_RESTRICTION_TYPES:
            raise ValueError(f"Unknown restriction type: {t!r}")
        if t not in restriction_types:
            restriction_types.append(t)

    restricted_locations = raw.get("restricted_locations") or []
    if not isinstance(restricted_locations, list) or not all(
        isinstance(x, str) for x in restricted_locations
    ):
        raise ValueError("restricted_locations must be a list of strings")

    allowed_locations = raw.get("allowed_locations") or []
    if not isinstance(allowed_locations, list) or not all(
        isinstance(x, str) for x in allowed_locations
    ):
        raise ValueError("allowed_locations must be a list of strings")

    reasoning = raw.get("reasoning")
    if not isinstance(reasoning, str):
        raise ValueError("reasoning must be a string")

    evidence_raw = raw.get("evidence") or []
    if not isinstance(evidence_raw, list):
        raise ValueError("evidence must be a list")
    evidence = []
    for item in evidence_raw:
        if not isinstance(item, dict):
            raise ValueError("evidence entries must be objects")
        quote = item.get("quote")
        interpretation = item.get("interpretation")
        if not isinstance(quote, str) or not quote.strip():
            raise ValueError("evidence quote must be a non-empty string")
        if not isinstance(interpretation, str):
            raise ValueError("evidence interpretation must be a string")
        evidence.append({"quote": quote, "interpretation": interpretation})

    configuration_match = raw.get("configuration_match")
    if not isinstance(configuration_match, str):
        raise ValueError("configuration_match must be a string")

    confidence = raw.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise ValueError("confidence must be a number")
    confidence = float(confidence)
    if not (0.0 <= confidence <= 1.0):
        raise ValueError("confidence must be between 0 and 1")

    result = {
        "decision": decision,
        "has_location_restriction": has_restriction,
        "restriction_types": restriction_types,
        "restricted_locations": restricted_locations,
        "allowed_locations": allowed_locations,
        "reasoning": reasoning,
        "evidence": evidence,
        "configuration_match": configuration_match,
        "confidence": confidence,
    }

    # Consistency checks between decision and restriction flag.
    if decision == "compatible" and has_restriction:
        # Do not silently accept contradictions; normalize to a conservative
        # uncertain result only when the model claims a restriction exists.
        result = dict(result)
        result["decision"] = "uncertain"
        result["note"] = (
            "Model reported a location restriction but decision 'compatible'; "
            "downgraded to uncertain for manual review."
        )

    # Evidence must be verbatim substrings of the description.
    norm_desc = _normalize_for_match(description_text)
    verified_evidence = []
    for item in result["evidence"]:
        if _normalize_for_match(item["quote"]) in norm_desc:
            verified_evidence.append(item)
        else:
            print(
                f"WARNING: discarding unverified AI evidence quote "
                f"(not found verbatim in description): {item['quote'][:80]!r}",
                file=sys.stderr,
            )
    result["evidence"] = verified_evidence
    result["evidence_verified"] = True
    return result


def _normalize_for_match(text: str) -> str:
    """Whitespace/quote-normalized text used for substring evidence checks."""
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    text = text.replace("\u201c", '"').replace("\u201d", '"')
    return re.sub(r"\s+", " ", text)


# ---------------------------------------------------------------------------
# Phase 1: description downloading
# ---------------------------------------------------------------------------

_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style|noscript|template|svg|iframe)\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_NAV_KEYWORDS = re.compile(
    r"navigation|navbar|nav-menu|site-nav|breadcrumbs|breadcrumb|footer|"
    r"cookie|consent|gdpr|subscribe|newsletter|signup|sign-up|login|log-in|"
    r"social-share|share-buttons|advertisement|adsbygoogle|ad-banner",
    re.IGNORECASE,
)
_BLOCK_TAGS = re.compile(
    r"</?\s*(script|style|noscript|nav|footer|header|aside|form|iframe|svg|template)\b[^>]*>",
    re.IGNORECASE,
)
_HEADING_RE = re.compile(r"<h[1-6]\b[^>]*>(.*?)</h[1-6]\s*>", re.IGNORECASE | re.DOTALL)
_LIST_RE = re.compile(r"<(ul|ol)\b[^>]*>(.*?)</\1\s*>", re.IGNORECASE | re.DOTALL)
_LIST_ITEM_RE = re.compile(r"<li\b[^>]*>(.*?)</li\s*>", re.IGNORECASE | re.DOTALL)
_PARA_RE = re.compile(r"<p\b[^>]*>(.*?)</p\s*>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")


def _strip_tags(fragment: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", fragment, flags=re.IGNORECASE)
    text = _TAG_RE.sub(" ", text)
    text = html_lib.unescape(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text)
    return text.strip()


def _clean_text(text: str) -> str:
    text = text.replace("\u00a0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


_COOKIE_CHROME_RE = re.compile(
    r"we (?:use|and other sites use|and third parties use)\s+cookies"
    r"|accept (?:all |our )?cookies"
    r"|cookie (?:policy|settings|preferences|consent|notice)"
    r"|manage (?:your |the )?cookies"
    r"|privacy preferences"
    r"|this (?:website|site) uses? (?:tracking )?cookies"
    r"|by (?:continuing|browsing)[^.]{0,60}you (?:agree|accept)",
    re.IGNORECASE,
)


def _looks_like_page_chrome(text: str) -> bool:
    """True when the extracted text is essentially cookie/navigation chrome
    rather than a job description (e.g. a consent wall)."""
    stripped = text.strip()
    if not stripped:
        return True
    # Very short text that mostly consists of cookie/consent phrasing.
    if len(stripped) < 400:
        matches = _COOKIE_CHROME_RE.findall(stripped)
        if matches:
            return True
    return False


class ExtractionError(ValueError):
    """Raised when no meaningful job description can be extracted.

    `kind` classifies the failure for diagnostics and retry policy:
    empty_html, cookie_wall, javascript_required, missing_description.
    """

    def __init__(self, message: str, kind: str = "missing_description"):
        super().__init__(message)
        self.kind = kind


# ---------------------------------------------------------------------------
# Optional BeautifulSoup-based extraction (graceful degradation: if bs4 or a
# parser is unavailable, the regex-based passes still work).
# ---------------------------------------------------------------------------

try:  # pragma: no cover - depends on the environment
    from bs4 import BeautifulSoup

    _SOUP_PARSER = "lxml"
    try:
        BeautifulSoup("<p>x</p>", "lxml")
    except Exception:
        _SOUP_PARSER = "html.parser"
except ImportError:  # pragma: no cover
    BeautifulSoup = None  # type: ignore[assignment]
    _SOUP_PARSER = ""


def _make_soup(html: str):
    if BeautifulSoup is None:
        return None
    try:
        return BeautifulSoup(html, _SOUP_PARSER)
    except Exception:
        try:
            return BeautifulSoup(html, "html.parser")
        except Exception:
            return None


# Platform-specific description containers (beyond the generic id/class
# patterns below). Selectors are applied with BeautifulSoup; failures are
# silently ignored so one unusual page cannot break extraction.
PLATFORM_SELECTORS = [
    ("#jobDescriptionText", "platform:indeed"),
    (".show-more-less-html__markup", "platform:linkedin"),
    (".description__text", "platform:linkedin"),
    ("[itemprop='description']", "microdata"),
    ("#job_description", "platform:workable"),
    (".job-details", "platform:smartrecruiters"),
]

# Elements that are never part of a job description. Case-insensitive
# substring matches on id/class; applied only when soupsieve is available.
_CHROME_CSS_SELECTOR = ",".join([
    "nav", "footer", "aside", "form", "header", "script", "style",
    "noscript", "iframe", "svg", "template", "button",
    "[id*='cookie' i]", "[class*='cookie' i]",
    "[id*='consent' i]", "[class*='consent' i]",
    "[class*='onetrust' i]", "[class*='truste' i]", "[class*='quantcast' i]",
    "[class*='advert' i]", "[class*='ad-banner' i]", "[class*='adsbygoogle' i]",
    "[class*='doubleclick' i]", "[class*='sponsored' i]",
    "[class*='social' i]", "[class*='share' i]",
    "[class*='newsletter' i]", "[class*='subscribe' i]", "[class*='signup' i]",
    "[class*='breadcrumb' i]",
    "[role='navigation']", "[role='banner']", "[role='contentinfo']",
    "[role='search']",
])

_JS_REQUIRED_RE = re.compile(
    r"enable JavaScript|JavaScript (?:is|and) required|requires? JavaScript"
    r"|please turn (?:on|javascript)|you need to enable JavaScript"
    r"|<noscript[^>]*>[^<]*javascript",
    re.IGNORECASE,
)
_JS_APP_ROOT_RE = re.compile(
    r"id=[\"'](?:root|app|__next|__nuxt)[\"']|data-reactroot|ng-version=",
    re.IGNORECASE,
)
# Generic hints of client-side rendering (no explicit noscript message):
# external JS bundles or a tiny script-only page.
_JS_HINT_RE = re.compile(
    r"<script[^>]+src=[\"'][^\"']+\.js|<script[^>]*>\s*window\.",
    re.IGNORECASE,
)


def _json_ld_descriptions(html: str) -> list[str]:
    """All JobPosting description strings from JSON-LD blocks (handles
    @graph arrays and lists of nodes)."""
    out: list[str] = []
    for m in re.finditer(
        r'<script[^>]*application/ld\+json[^>]*>(.*?)</script\s*>',
        html,
        re.IGNORECASE | re.DOTALL,
    ):
        blob = m.group(1).strip()
        if not blob:
            continue
        try:
            data = json.loads(blob)
        except json.JSONDecodeError:
            continue
        queue: list[Any] = data if isinstance(data, list) else [data]
        while queue:
            node = queue.pop(0)
            if not isinstance(node, dict):
                continue
            graph = node.get("@graph")
            if isinstance(graph, list):
                queue.extend(x for x in graph if isinstance(x, dict))
            node_type = str(node.get("@type", "")).lower()
            if "jobposting" not in node_type:
                continue
            desc = node.get("description")
            if isinstance(desc, str) and desc.strip():
                out.append(desc.strip())
    return out


def _meta_description(html: str) -> str:
    """Best-effort <meta name=description> / og:description (last resort)."""
    best = ""
    for m in re.finditer(
        r'<meta[^>]+(?:name|property)\s*=\s*["\'](?:description|og:description)["\']'
        r'[^>]+content\s*=\s*["\'](.*?)["\']|'
        r'<meta[^>]+content\s*=\s*["\'](.*?)["\']'
        r'[^>]+(?:name|property)\s*=\s*["\'](?:description|og:description)["\']',
        html,
        re.IGNORECASE | re.DOTALL,
    ):
        value = html_lib.unescape(m.group(1) or m.group(2) or "").strip()
        if len(value) > len(best):
            best = value
    return best


def _looks_html(fragment: str) -> bool:
    return bool(re.search(r"<[a-z][a-z0-9]*[\s>]", fragment, re.IGNORECASE))


def _render_description_fragment(fragment: str) -> str:
    """Render a description fragment (possibly HTML) to clean text."""
    if _looks_html(fragment):
        return _render_block(fragment)
    return _clean_text(fragment)


def _classify_extraction_failure(html: str, best_text: str) -> str:
    """Classify why extraction failed, for diagnostics and retry policy."""
    if best_text.strip() and _looks_like_page_chrome(best_text):
        return "cookie_wall"
    if _JS_REQUIRED_RE.search(html):
        return "javascript_required"
    # A nearly-empty body hosted by a JavaScript app framework: the content
    # is rendered client-side, so the plain fetch cannot contain it. Only
    # treat it as JS-required when there is real evidence of client-side
    # rendering; a bare empty body is a broken/empty page instead.
    body_m = re.search(r"<body\b[^>]*>(.*)</body\s*>", html, re.IGNORECASE | re.DOTALL)
    body = body_m.group(1) if body_m else html
    text_len = len(_clean_text(_strip_tags(_COMMENT_RE.sub(" ", body))))
    if text_len < 200 and _JS_APP_ROOT_RE.search(html):
        return "javascript_required"
    if text_len < 50 and _JS_HINT_RE.search(html):
        return "javascript_required"
    return "missing_description"


def extract_description(html: str) -> tuple[str, str]:
    """Extract the main job description from a job page.

    Returns (text, method). Raises ExtractionError (a ValueError subclass
    with a `.kind` classification) when no meaningful description can be
    found. Never returns navigation-only or cookie-notice content as a
    valid description: the caller must enforce a minimum length.

    Extraction methods, in priority order:
      json-ld            JSON-LD JobPosting structured data
      platform:*         platform-specific containers (Indeed, LinkedIn, ...)
      microdata          itemprop="description"
      container          well-known description containers by id/class
      generic-body       whole-body render with chrome elements removed
      block-render       regex block render (no-bs4 fallback)
      meta-description   meta/og description (last resort, may be truncated)
    """
    if not html or not html.strip():
        raise ExtractionError("Empty HTML content", kind="empty_html")

    candidates: list[tuple[int, str, str]] = []  # (bonus, text, method)

    def add(bonus: int, raw_text: str, method: str) -> None:
        text = _clean_text(raw_text or "")
        if text:
            candidates.append((bonus, text, method))

    # 1. JSON-LD JobPosting structured data (common on job boards).
    #    Must run BEFORE script/style blocks are stripped.
    for desc in _json_ld_descriptions(html):
        add(10000, _render_description_fragment(desc), "json-ld")

    # Remove comments and script/style blocks for the HTML-based passes.
    cleaned = _COMMENT_RE.sub(" ", html)
    cleaned = _SCRIPT_STYLE_RE.sub(" ", cleaned)

    soup = _make_soup(html)
    if soup is not None:
        # 2. Platform-specific and microdata containers.
        for selector, method in PLATFORM_SELECTORS:
            try:
                for el in soup.select(selector):
                    text = _render_block(str(el))
                    if text:
                        add(5000, text, method)
            except Exception:
                continue

    # 3. Well-known description containers by id/class (regex pass; works
    #    without bs4). Strip nav/footer/aside/form blocks inside them first.
    container_pattern = (
        r'<(article|div|section|main)\b[^>]*(?:id|class)\s*=\s*"[^"]*'
        r'(?:job-?description|description|job-?details|jobad|job-content'
        r'|content|posting|detail)[^"]*"[^>]*>(.*?)</\1\s*>'
    )
    for m in re.finditer(container_pattern, cleaned, re.IGNORECASE | re.DOTALL):
        body = _NAV_KEYWORD_BLOCK_RE.sub(" ", m.group(2))
        text = _render_block(body)
        if text:
            add(2000, text, "container")

    # 4. Generic whole-body render with chrome elements removed (bs4 pass).
    if soup is not None:
        try:
            for el in soup.select(_CHROME_CSS_SELECTOR):
                el.decompose()
            body_el = soup.body or soup
            text = _render_block(str(body_el))
            if text:
                add(500, text, "generic-body")
        except Exception:
            pass

    # 5. Regex block-level render of the body (fallback without bs4): nav,
    #    footer, header, aside and form blocks are removed with their content.
    body_m = re.search(r"<body\b[^>]*>(.*)</body\s*>", cleaned, re.IGNORECASE | re.DOTALL)
    body = body_m.group(1) if body_m else cleaned
    body = _CHROME_BLOCK_RE.sub(" ", body)
    body = _BLOCK_TAGS.sub(" ", body)
    add(0, _render_block(body), "block-render")

    # Prefer higher-priority methods; within a method prefer the longest.
    bonus, best_text, best_method = max(
        candidates, key=lambda c: c[0] + len(c[1])
    ) if candidates else (0, "", "")
    best_text = best_text.strip()

    if len(best_text) < MIN_DESCRIPTION_CHARS or _looks_like_page_chrome(best_text):
        # Last resort: meta description (may be a truncated summary, but it
        # is real content and clearly labelled in the report).
        meta = _meta_description(html)
        if (
            len(meta) >= MIN_DESCRIPTION_CHARS
            and not _looks_like_page_chrome(meta)
        ):
            if len(meta) > MAX_DESCRIPTION_CHARS:
                meta = meta[:MAX_DESCRIPTION_CHARS]
            return meta, "meta-description"
        kind = _classify_extraction_failure(html, best_text)
        detail = f"extracted {len(best_text)} chars"
        if kind == "cookie_wall":
            detail += ", page appears to be cookie/consent content"
        elif kind == "javascript_required":
            detail += ", page appears to require JavaScript rendering"
        raise ExtractionError(
            f"No meaningful description found ({detail})", kind=kind
        )

    if len(best_text) > MAX_DESCRIPTION_CHARS:
        best_text = best_text[:MAX_DESCRIPTION_CHARS]
    return best_text, best_method


def _render_block(html_fragment: str) -> str:
    """Render an HTML fragment to text, preserving paragraphs, lists, headings."""
    fragment = _NAV_KEYWORD_BLOCK_RE.sub(" ", html_fragment)
    parts: list[str] = []
    pos = 0
    for m in re.finditer(
        r"<h[1-6]\b[^>]*>.*?</h[1-6]\s*>|<(?:ul|ol)\b[^>]*>.*?</(?:ul|ol)\s*>|<p\b[^>]*>.*?</p\s*>",
        html_fragment,
        re.IGNORECASE | re.DOTALL,
    ):
        if m.start() > pos:
            loose = _clean_text(_strip_tags(html_fragment[pos:m.start()]))
            if len(loose) >= 20:
                parts.append(loose)
        pos = m.end()
        tag = m.group(0)[:4].lower()
        if tag.startswith("<h"):
            text = _clean_text(_strip_tags(re.sub(r"^<h[1-6][^>]*>|</h[1-6]\s*>$", "", m.group(0), flags=re.IGNORECASE | re.DOTALL)))
            if text:
                parts.append(f"## {text}")
        elif tag.startswith("<u") or tag.startswith("<ol") or tag.startswith("<ul"):
            items = []
            for li in _LIST_ITEM_RE.findall(m.group(0)):
                item_text = _clean_text(_strip_tags(li))
                if item_text:
                    items.append(f"- {item_text}")
            if items:
                parts.append("\n".join(items))
        else:
            text = _clean_text(_strip_tags(re.sub(r"^<p[^>]*>|</p\s*>$", "", m.group(0), flags=re.IGNORECASE | re.DOTALL)))
            if text:
                parts.append(text)
    if pos < len(html_fragment):
        loose = _clean_text(_strip_tags(html_fragment[pos:]))
        if len(loose) >= 20:
            parts.append(loose)
    return _clean_text("\n\n".join(parts))


_NAV_KEYWORD_BLOCK_RE = re.compile(
    r"<(nav|footer|aside|form)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL
)
# Removes chrome elements together with their content (cookie notices, etc.).
_CHROME_BLOCK_RE = re.compile(
    r"<(nav|footer|aside|form|header)\b[^>]*>.*?</\1\s*>|<(nav|footer|aside|form|header)\b[^>]*/>",
    re.IGNORECASE | re.DOTALL,
)


# ---------------------------------------------------------------------------
# Optional headless-browser fallback (only for JS-rendered pages).
#
# Uses an already-installed browser binary (chromium/google-chrome/...) via
# subprocess — no Python driver and no new dependency is required. It is a
# LAST RESORT: only invoked when plain fetching + extraction fails and the
# page looks like it is rendered client-side. Browsers are never used to
# bypass logins, paywalls, CAPTCHAs or other access restrictions.
# ---------------------------------------------------------------------------

_BROWSER_BIN_CANDIDATES = (
    "chromium", "chromium-browser", "google-chrome", "google-chrome-stable",
    "chrome", "headless_shell",
)


def find_browser_binary() -> str | None:
    for name in _BROWSER_BIN_CANDIDATES:
        path = shutil.which(name)
        if path:
            return path
    return None


def render_with_headless_browser(url: str) -> str | None:
    """Return the fully-rendered HTML of `url`, or None if unavailable.

    Runs the browser headless with a virtual time budget so client-side
    rendering finishes, then dumps the DOM. Never raises."""
    binary = find_browser_binary()
    if binary is None or not BROWSER_RENDER_ENABLED:
        return None
    cmd = [
        binary,
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        f"--virtual-time-budget={BROWSER_RENDER_TIMEOUT * 1000}",
        f"--user-agent={USER_AGENT}",
        "--dump-dom",
        url,
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, timeout=BROWSER_RENDER_TIMEOUT + 20,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    html = proc.stdout.decode("utf-8", errors="replace")
    return html if html.strip() else None


class DomainThrottle:
    """Per-domain concurrency limiting + polite delay between requests."""

    def __init__(self, max_workers_per_domain: int = PER_DOMAIN_WORKERS,
                 min_interval: float = 0.5):
        self._semaphores: dict[str, threading.Semaphore] = {}
        self._lock = threading.Lock()
        self._last_request: dict[str, float] = {}
        self._max = max(1, max_workers_per_domain)
        self._min_interval = min_interval

    def _get(self, domain: str) -> threading.Semaphore:
        with self._lock:
            sem = self._semaphores.get(domain)
            if sem is None:
                sem = threading.Semaphore(self._max)
                self._semaphores[domain] = sem
            return sem

    def acquire(self, domain: str) -> None:
        sem = self._get(domain)
        sem.acquire()
        with self._lock:
            last = self._last_request.get(domain, 0.0)
            wait = self._min_interval - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
            self._last_request[domain] = time.monotonic()

    def release(self, domain: str) -> None:
        self._get(domain).release()


def decode_response_body(resp_bytes: bytes, content_type: str) -> str:
    """Decode bytes honoring charset in Content-Type, then HTML meta charset."""
    charset = None
    m = re.search(r"charset=([\w-]+)", content_type or "", re.IGNORECASE)
    if m:
        charset = m.group(1)
    text = None
    if charset:
        try:
            text = resp_bytes.decode(charset, errors="strict")
        except (LookupError, UnicodeDecodeError):
            text = None
    if text is None:
        # Look for an HTML meta charset declaration.
        head = resp_bytes[:4096]
        m = re.search(rb'charset=["\']?([\w-]+)', head, re.IGNORECASE)
        if m:
            try:
                text = resp_bytes.decode(m.group(1).decode("ascii"), errors="strict")
            except (LookupError, UnicodeDecodeError):
                text = None
    if text is None:
        text = resp_bytes.decode("utf-8", errors="replace")
    return text


# ---------------------------------------------------------------------------
# Error classification
# ---------------------------------------------------------------------------

# Failures that will not fix themselves: do not re-download on later runs
# (unless --refresh is given). Temporary failures ARE retried on later runs.
PERMANENT_FAILURE_KINDS = frozenset({
    "http_401", "http_403", "http_404", "http_410",
})

ERROR_KIND_DESCRIPTIONS = {
    "invalid_url": "URL is not http(s)",
    "http_401": "authentication required (permanent; not bypassed)",
    "http_403": "access forbidden / bot-blocked (permanent; not bypassed)",
    "http_404": "job page no longer exists (permanent)",
    "http_410": "job page permanently removed (permanent)",
    "http_429": "rate limited (temporary; will retry later)",
    "http_5xx": "server error (temporary; will retry later)",
    "timeout": "request timed out (temporary; will retry later)",
    "network": "network/connection error (temporary; will retry later)",
    "non_html": "response is not an HTML page",
    "empty_html": "server returned an empty page",
    "cookie_wall": "page shows only cookie/consent content",
    "javascript_required": "page content is rendered by JavaScript",
    "missing_description": "page loaded but no job description found",
    "too_short": "extracted description below minimum length",
    "unknown": "unclassified failure",
}


def _classify_http_status(status: int) -> str:
    if status in (401, 403, 404, 410):
        return f"http_{status}"
    if status == 429:
        return "http_429"
    if 500 <= status < 600:
        return "http_5xx"
    return "http_4xx"


def _parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header (delta-seconds or HTTP date) into seconds,
    capped at RETRY_AFTER_CAP. Returns None when absent/unparseable."""
    if not value:
        return None
    value = value.strip()
    try:
        seconds = float(value)
        return max(0.0, min(seconds, RETRY_AFTER_CAP))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    delta = (when - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, min(delta, RETRY_AFTER_CAP))


def download_url(url: str, timeout: int = DOWNLOAD_CONNECT_TIMEOUT,
                 opener: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Fetch a URL with retries and backoff. Returns a result dict; never raises
    for HTTP/network failures (they are reported in the dict).

    Retry policy:
    - Temporary failures (429, 5xx, timeouts, connection errors) are retried
      up to MAX_RETRIES times with exponential backoff + jitter; an explicit
      Retry-After header on 429/5xx responses is honored (capped).
    - Permanent failures (401/403/404/410 and other 4xx) are never retried
      and never circumvented.
    """
    result: dict[str, Any] = {
        "final_url": None,
        "http_status": None,
        "content_type": None,
        "html": None,
        "error": None,
        "error_kind": None,
        "retries": 0,
        "retry_after_seconds": None,
    }
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        result["error"] = f"invalid URL: {url!r}"
        result["error_kind"] = "invalid_url"
        return result

    opener = opener or urllib.request.urlopen
    deadline = time.monotonic() + DOWNLOAD_TOTAL_TIMEOUT
    last_exc: Exception | None = None
    for attempt in range(MAX_RETRIES + 1):
        req = urllib.request.Request(url, headers=dict(REQUEST_HEADERS))
        try:
            # Per-read timeout shrinks as the overall budget runs down.
            remaining = deadline - time.monotonic()
            read_timeout = max(1.0, min(float(timeout), remaining))
            with opener(req, timeout=read_timeout) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                body = resp.read()
                content_type = ""
                retry_after = None
                headers = getattr(resp, "headers", None)
                if headers is not None:
                    content_type = headers.get("Content-Type", "") or ""
                    retry_after = _parse_retry_after(headers.get("Retry-After"))
                final_url = resp.geturl() if hasattr(resp, "geturl") else url
            result["http_status"] = status
            result["content_type"] = content_type
            result["final_url"] = final_url
            status = int(status) if status else 200
            if status >= 400:
                kind = _classify_http_status(status)
                result["error_kind"] = kind
                result["error"] = f"HTTP {status}"
                result["retry_after_seconds"] = retry_after
                if kind in ("http_429", "http_5xx") and attempt < MAX_RETRIES:
                    wait = _backoff_delay(attempt, retry_after)
                    result["retries"] += 1
                    time.sleep(wait)
                    continue
                # Permanent client error (or retries exhausted): report, do not
                # retry, do not circumvent.
                return result
            result["html"] = decode_response_body(body, content_type)
            result["error"] = None
            result["error_kind"] = None
            return result
        except urllib.error.HTTPError as exc:
            result["http_status"] = exc.code
            result["final_url"] = url
            headers = exc.headers
            retry_after = _parse_retry_after(
                headers.get("Retry-After") if headers else None)
            result["retry_after_seconds"] = retry_after
            kind = _classify_http_status(exc.code)
            result["error_kind"] = kind
            result["error"] = f"HTTP {exc.code}"
            if kind in ("http_429", "http_5xx") and attempt < MAX_RETRIES:
                result["retries"] += 1
                time.sleep(_backoff_delay(attempt, retry_after))
                continue
            return result
        except (TimeoutError, socket.timeout) as exc:
            last_exc = exc
            result["error_kind"] = "timeout"
            result["error"] = f"timeout: {exc}"
        except (urllib.error.URLError, OSError, ValueError, HTTPException) as exc:
            last_exc = exc
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (TimeoutError, socket.timeout)):
                result["error_kind"] = "timeout"
                result["error"] = f"timeout: {reason}"
            else:
                result["error_kind"] = "network"
                result["error"] = f"{type(exc).__name__}: {reason}"

        if attempt < MAX_RETRIES and time.monotonic() < deadline:
            result["retries"] += 1
            time.sleep(_backoff_delay(attempt, None))

    if result["error_kind"] in (None, "timeout", "network"):
        detail = f"{type(last_exc).__name__}: {last_exc}" if last_exc else \
            "request failed"
        if result["error_kind"] == "timeout":
            result["error"] = f"timeout after {MAX_RETRIES + 1} attempts"
        else:
            result["error"] = detail
        result.setdefault("error_kind", "network")
    return result


def _backoff_delay(attempt: int, retry_after: float | None) -> float:
    """Exponential backoff with jitter; an explicit Retry-After wins."""
    if retry_after is not None:
        return retry_after
    delay = RETRY_BACKOFF_BASE * (2 ** attempt)
    delay = min(delay, RETRY_BACKOFF_CAP)
    return delay + random.uniform(0, min(1.0, delay / 2))


def download_job(job: dict[str, Any], throttle: DomainThrottle,
                 opener: Callable[..., Any] | None = None,
                 allow_browser_fallback: bool = True) -> dict[str, Any]:
    """Download and extract the description for one job. Returns a record that
    preserves the full original job metadata. Never raises.

    The record carries diagnostics for every failure mode: `error_kind`
    (see ERROR_KIND_DESCRIPTIONS), `http_status`, `retries` and
    `download_error`."""
    record: dict[str, Any] = dict(job)
    record["download_status"] = "failed"
    record["http_status"] = None
    record["extraction_method"] = None
    record["download_error"] = None
    record["error_kind"] = None
    record["retries"] = 0
    record["downloaded_at"] = None
    record["content_hash"] = None

    url = str(job.get("url") or "").strip()
    if not url:
        record["download_error"] = "no URL in job record"
        record["error_kind"] = "invalid_url"
        return record

    domain = urllib.parse.urlparse(url).netloc.lower()
    throttle.acquire(domain)
    try:
        fetched = download_url(url, opener=opener)
    finally:
        throttle.release(domain)

    record["http_status"] = fetched["http_status"]
    record["final_url"] = fetched["final_url"] or url
    record["retries"] = fetched.get("retries", 0)
    record["error_kind"] = fetched.get("error_kind") or "unknown"
    if fetched["error"]:
        record["download_error"] = fetched["error"]
        return record

    content_type = fetched["content_type"] or ""
    html_text = fetched["html"] or ""
    if "html" not in content_type.lower() and "xml" not in content_type.lower() \
            and not html_text.lstrip().startswith("<"):
        record["error_kind"] = "non_html"
        record["download_error"] = \
            f"non-HTML response (Content-Type: {content_type or 'unknown'})"
        return record

    try:
        text, method = extract_description(html_text)
    except ExtractionError as exc:
        kind = getattr(exc, "kind", "missing_description")
        record["error_kind"] = kind
        # Last resort for client-rendered pages: an already-installed
        # headless browser (no new dependency). Never used to bypass access
        # restrictions; only to render pages whose content is JS-generated.
        if allow_browser_fallback and kind == "javascript_required" \
                and BROWSER_RENDER_ENABLED:
            rendered = render_with_headless_browser(url)
            if rendered:
                try:
                    text, method = extract_description(rendered)
                    if (
                        len(text.strip()) >= MIN_DESCRIPTION_CHARS
                        and not _looks_like_page_chrome(text)
                    ):
                        record["description_text"] = text
                        record["extraction_method"] = method
                        record["rendered_with"] = "headless-browser"
                        record["download_status"] = "success"
                        record["content_hash"] = sha256_text(text)
                        record["downloaded_at"] = now_iso()
                        record["error_kind"] = None
                        record["download_error"] = None
                        return record
                except ExtractionError:
                    pass  # fall through: report the original plain-fetch failure
        record["download_error"] = f"extraction failed: {exc}"
        return record

    if len(text.strip()) < MIN_DESCRIPTION_CHARS:
        record["error_kind"] = "too_short"
        record["download_error"] = (
            f"description too short or navigation-only ({len(text.strip())} chars)"
        )
        return record

    record["description_text"] = text
    record["extraction_method"] = method
    record["download_status"] = "success"
    record["content_hash"] = sha256_text(text)
    record["downloaded_at"] = now_iso()
    record["error_kind"] = None
    record["download_error"] = None
    return record


def phase_download(jobs: list[dict[str, Any]], workers: int, refresh: bool,
                   existing_descriptions: dict[str, dict[str, Any]],
                   output_path: Path, report_path: Path,
                   opener: Callable[..., Any] | None = None,
                   progress: Callable[[str], None] | None = None) -> dict[str, dict[str, Any]]:
    """Run the concurrent download phase. Returns {job_key: record}."""
    emit = progress or (lambda msg: print(msg, flush=True))
    emit("PHASE 1: DOWNLOADING DESCRIPTIONS")
    emit(f"Jobs: {len(jobs)} | workers: {workers} | refresh: {refresh}")
    emit("")

    results: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
    report_entries: list[dict[str, Any]] = []
    lock = threading.Lock()
    counter = {"done": 0}
    throttle = DomainThrottle()

    def label(job: dict[str, Any]) -> str:
        title = str(job.get("title") or "")[:40]
        return title or str(job.get("url") or job.get("source_id") or "?")

    def worker(job: dict[str, Any]) -> dict[str, Any]:
        key = job_key(job)
        with lock:
            counter["done"] += 1
            n = counter["done"]

        # Cache reuse: same URL and unchanged content -> skip the download.
        cached = existing_descriptions.get(key)
        url = str(job.get("url") or "").strip()
        if (
            not refresh
            and cached
            and cached.get("download_status") == "success"
            and str(cached.get("url", "")).strip().rstrip("/") == url.rstrip("/")
        ):
            record = dict(job)
            for field in ("final_url", "http_status", "extraction_method",
                          "downloaded_at", "content_hash", "description_text"):
                if field in cached:
                    record[field] = cached[field]
            record["download_status"] = "cached"
            record["cache_hit"] = True
            return record

        # Permanent-failure caching: 401/403/404/410 and other non-self-
        # healing failures recorded on a previous run are NOT re-downloaded
        # (they will not fix themselves, and re-fetching wastes bandwidth and
        # hammers the site). Temporary failures (429/5xx/timeouts/network)
        # are retried on every run. --refresh overrides everything.
        if (
            not refresh
            and cached
            and cached.get("download_status") == "failed"
            and cached.get("error_kind") in PERMANENT_FAILURE_KINDS
            and str(cached.get("url", "")).strip().rstrip("/") == url.rstrip("/")
        ):
            record = dict(job)
            for field in ("final_url", "http_status", "error_kind",
                          "download_error", "downloaded_at"):
                if field in cached:
                    record[field] = cached[field]
            record["download_status"] = "failed"
            record["cache_hit"] = True
            record["note"] = (
                "permanent failure from a previous run; not re-downloaded "
                "(use --refresh to retry)"
            )
            emit(f"[{n}/{len(jobs)}] Skipping {label(job)} "
                 f"({record.get('error_kind')}: permanent failure)")
            return record

        emit(f"[{n}/{len(jobs)}] Downloading {label(job)}")
        record = download_job(job, throttle, opener=opener)
        record["cache_hit"] = False
        record["failed_at"] = (
            now_iso() if record.get("download_status") == "failed" else None
        )
        return record

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(worker, job) for job in jobs]
        for fut in as_completed(futures):
            record = fut.result()
            results[job_key(record)] = record

    # Merge with previous cache entries:
    # - a failed re-download never overwrites a good cached description
    # - permanent failures from previous runs are carried forward so later
    #   runs skip them without re-fetching
    merged: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
    for job in jobs:
        key = job_key(job)
        new = results.get(key)
        old = existing_descriptions.get(key)
        if new and new.get("download_status") in ("success", "cached"):
            merged[key] = new
        elif old and old.get("download_status") == "success":
            # Fresh attempt failed; keep the old successful description.
            old = dict(old)
            old["download_status"] = "cached"
            old["cache_hit"] = True
            old["note"] = "re-download failed; kept previous successful description"
            merged[key] = old
        elif new and new.get("download_status") == "failed":
            if (
                not refresh
                and old
                and old.get("download_status") == "failed"
                and old.get("error_kind") in PERMANENT_FAILURE_KINDS
            ):
                # Permanent failure known from before: keep the original
                # diagnosis instead of overwriting it with a fresh attempt.
                old = dict(old)
                old["cache_hit"] = True
                old.setdefault(
                    "note",
                    "permanent failure from a previous run; not re-downloaded "
                    "(use --refresh to retry)",
                )
                merged[key] = old
            else:
                merged[key] = new
        elif new:
            merged[key] = new
        elif old:
            merged[key] = old

    # Download report (one entry per job in shortlist order).
    success = failed = cached = 0
    for job in jobs:
        key = job_key(job)
        rec = merged.get(key, {})
        status = rec.get("download_status", "failed")
        if status == "success":
            success += 1
        elif status == "cached":
            cached += 1
        else:
            failed += 1
        report_entries.append({
            "source_id": job.get("source_id"),
            "title": job.get("title"),
            "company": job.get("company"),
            "url": job.get("url"),
            "download_status": status,
            "http_status": rec.get("http_status"),
            "final_url": rec.get("final_url"),
            "extraction_method": rec.get("extraction_method"),
            "content_hash": rec.get("content_hash"),
            "downloaded_at": rec.get("downloaded_at"),
            "error": rec.get("download_error"),
            "error_kind": rec.get("error_kind"),
            "retries": rec.get("retries", 0),
            "cache_hit": rec.get("cache_hit", False),
            "note": rec.get("note"),
        })

    # Failure-type breakdown for diagnostics.
    failures_by_kind: dict[str, int] = {}
    for rec in merged.values():
        if rec.get("download_status") == "failed":
            kind = rec.get("error_kind") or "unknown"
            failures_by_kind[kind] = failures_by_kind.get(kind, 0) + 1

    descriptions_payload = {
        "generated_at": now_iso(),
        "count": len(merged),
        "descriptions": list(merged.values()),
    }
    write_json_atomic(output_path, descriptions_payload)

    report_payload = {
        "generated_at": now_iso(),
        "count": len(report_entries),
        "success": success,
        "cached": cached,
        "failed": failed,
        "failures_by_kind": failures_by_kind,
        "jobs": report_entries,
    }
    write_json_atomic(report_path, report_payload)

    emit(f"\n[{len(jobs)}/{len(jobs)}] Download complete")
    emit(f"\nSuccessful: {success}")
    emit(f"Cached (reused): {cached}")
    emit(f"Failed: {failed}")
    for kind, count in sorted(failures_by_kind.items(),
                              key=lambda kv: -kv[1]):
        detail = ERROR_KIND_DESCRIPTIONS.get(kind, kind)
        emit(f"  - {kind}: {count} ({detail})")
    return merged


# ---------------------------------------------------------------------------
# Phase 2: sequential AI evaluation
# ---------------------------------------------------------------------------

def load_cached_evaluations(path: Path) -> dict[str, dict[str, Any]]:
    data = load_json(path)
    if not isinstance(data, dict):
        return {}
    out = {}
    for rec in data.get("evaluations") or []:
        if isinstance(rec, dict) and rec.get("job_key"):
            out[rec["job_key"]] = rec
    return out


def evaluation_cache_valid(rec: dict[str, Any], content_hash: str,
                           config_hash: str) -> bool:
    return (
        rec.get("status") == "evaluated"
        and rec.get("content_hash") == content_hash
        and rec.get("config_hash") == config_hash
        and rec.get("prompt_version") == PROMPT_VERSION
    )


def evaluate_one(client: AIClient, job: dict[str, Any], description: str,
                 prefs: dict[str, Any]) -> dict[str, Any]:
    """One AI evaluation with a controlled retry (count from config/llm.json).
    Raises AIError when the model output cannot be used."""
    user_prompt = build_user_prompt(job, prefs, description)
    max_retries = client.max_retries() if hasattr(client, "max_retries") else AI_MAX_RETRIES
    last_error: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            raw = client.chat(SYSTEM_PROMPT, user_prompt)
        except AIError as exc:
            last_error = exc
            continue
        try:
            parsed = extract_json_object(raw)
            return validate_ai_response(parsed, description)
        except (ValueError, json.JSONDecodeError) as exc:
            last_error = exc
            # Controlled retry: ask the model to fix its output.
            try:
                raw = client.chat(
                    SYSTEM_PROMPT,
                    user_prompt
                    + f"\n\nYour previous response was invalid: {exc}. "
                    "Respond again with ONLY the valid JSON object.",
                )
                parsed = extract_json_object(raw)
                return validate_ai_response(parsed, description)
            except Exception as exc2:
                last_error = exc2
                break
    raise AIError(str(last_error) if last_error else "unknown AI failure")


def phase_evaluate(jobs: list[dict[str, Any]],
                   descriptions: dict[str, dict[str, Any]],
                   prefs: dict[str, Any],
                   evaluations_path: Path,
                   reevaluate: bool,
                   client: AIClient,
                   progress: Callable[[str], None] | None = None) -> dict[str, dict[str, Any]]:
    """Run the sequential AI evaluation phase. Returns {job_key: evaluation}.

    Evaluations are strictly sequential: one AI request at a time, in input
    order. `client` only needs a `.chat(system, user)` method.
    """
    emit = progress or (lambda msg: print(msg, flush=True))
    to_eval = [(job, descriptions.get(job_key(job))) for job in jobs]

    cached = load_cached_evaluations(evaluations_path)
    results: "OrderedDict[str, dict[str, Any]]" = OrderedDict()

    evaluable: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for job, desc in to_eval:
        if not desc or desc.get("download_status") not in ("success", "cached"):
            results[job_key(job)] = {
                "job_key": job_key(job),
                "source_id": job.get("source_id"),
                "title": job.get("title"),
                "company": job.get("company"),
                "url": job.get("url"),
                "status": "no_description",
                "decision": None,
                "error": "no successfully downloaded description",
            }
            continue
        evaluable.append((job, desc))

    emit("\nPHASE 2: AI LOCATION EVALUATION")
    model_ref = getattr(getattr(client, "config", None), "get", None)
    if model_ref:
        emit(f"Model: {client.config['model_ref']} | prompt version: {PROMPT_VERSION}\n")
    else:
        emit(f"Prompt version: {PROMPT_VERSION}\n")
    total_eval = len(evaluable)
    pending = []
    for idx, (job, desc) in enumerate(evaluable, start=1):
        key = job_key(job)
        rec = {
            "job_key": key,
            "source_id": job.get("source_id"),
            "title": job.get("title"),
            "company": job.get("company"),
            "url": job.get("url"),
            "content_hash": desc.get("content_hash"),
            "config_hash": prefs["hash"],
            "prompt_version": PROMPT_VERSION,
        }
        cached_rec = cached.get(key)
        if not reevaluate and cached_rec and evaluation_cache_valid(
            cached_rec, desc.get("content_hash", ""), prefs["hash"]
        ):
            rec.update({k: v for k, v in cached_rec.items()
                        if k in ("status", "decision", "has_location_restriction",
                                 "restriction_types", "restricted_locations",
                                 "allowed_locations", "reasoning", "evidence",
                                 "configuration_match", "confidence", "evaluated_at",
                                 "note", "evidence_verified")})
            rec.setdefault("status", "evaluated")
            rec["cache_hit"] = True
            results[key] = rec
            emit(f"[cached] {rec.get('title', '?')[:50]} -> {rec.get('decision')}")
            continue
        pending.append((key, job, desc, rec))

    total_pending = len(pending)
    for i, (key, job, desc, rec) in enumerate(pending, start=1):
        title = str(job.get("title") or "?")[:50]
        emit(f"[{i}/{total_pending}] Evaluating {title}")
        try:
            evaluation = evaluate_one(client, job, desc["description_text"], prefs)
            rec.update(evaluation)
            rec["status"] = "evaluated"
            rec["evaluated_at"] = now_iso()
            rec["cache_hit"] = False
        except AIError as exc:
            rec["status"] = "error"
            rec["error"] = str(exc)
            rec["decision"] = None
            rec["evaluated_at"] = now_iso()
            rec["cache_hit"] = False
            emit(f"    AI error: {exc}")
        results[key] = rec

    # Persist full evaluation state (including errors so they can be retried).
    write_json_atomic(evaluations_path, {
        "generated_at": now_iso(),
        "prompt_version": PROMPT_VERSION,
        "config_hash": prefs["hash"],
        "count": len(results),
        "evaluations": list(results.values()),
    })
    return results


# ---------------------------------------------------------------------------
# Exports
# ---------------------------------------------------------------------------

def export_decisions(jobs: list[dict[str, Any]],
                     descriptions: dict[str, dict[str, Any]],
                     evaluations: dict[str, dict[str, Any]],
                     out_dir: Path) -> dict[str, Path]:
    approved, rejected, review = [], [], []
    for job in jobs:
        key = job_key(job)
        desc = descriptions.get(key)
        ev = evaluations.get(key)
        record = dict(job)
        if desc and desc.get("download_status") in ("success", "cached"):
            record["description_text"] = desc.get("description_text")
            record["content_hash"] = desc.get("content_hash")
            record["final_url"] = desc.get("final_url")
        if ev:
            record["location_evaluation"] = {
                k: v for k, v in ev.items()
                if k not in ("job_key", "source_id", "title", "company", "url")
            }

        decision = ev.get("decision") if ev else None
        status = ev.get("status") if ev else None
        if status == "evaluated" and decision == "compatible":
            approved.append(record)
        elif status == "evaluated" and decision == "incompatible":
            rejected.append(record)
        else:
            # uncertain, AI error, no description, or not yet evaluated
            record["review_reason"] = (
                ev.get("error") if status == "error"
                else "no successfully downloaded description" if status == "no_description"
                else decision or "not evaluated"
            )
            review.append(record)

    paths = {
        "approved": out_dir / "location_approved.json",
        "rejected": out_dir / "location_rejected.json",
        "review": out_dir / "location_review.json",
    }
    for name, items in (("approved", approved), ("rejected", rejected), ("review", review)):
        write_json_atomic(paths[name], {
            "source": "remotejobdaily",
            "generated_at": now_iso(),
            "count": len(items),
            "jobs": items,
        })
    return paths


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download job descriptions and evaluate location restrictions with AI.",
    )
    parser.add_argument("--input", default=str(ROOT / "data" / "processed" / "shortlist.json"),
                        help="Path to the shortlist JSON (default: data/processed/shortlist.json)")
    parser.add_argument("--output-dir", default=str(ROOT / "data" / "processed"),
                        help="Directory for all outputs (default: data/processed)")
    parser.add_argument("--workers", type=int, default=8,
                        help="Number of download worker threads (default: 8)")
    parser.add_argument("--refresh", action="store_true",
                        help="Force re-download of all descriptions")
    parser.add_argument("--skip-download", action="store_true",
                        help="Skip downloading; evaluate previously saved descriptions")
    parser.add_argument("--reevaluate", action="store_true",
                        help="Force AI re-evaluation even when a cached evaluation exists")
    parser.add_argument("--config", default=str(ROOT / "config" / "filters.json"),
                        help="Path to filters config (default: config/filters.json)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    input_path = Path(args.input)
    out_dir = Path(args.output_dir)
    config_path = Path(args.config)

    print("=" * 70)
    print("JOB HUNTER — LOCATION RESTRICTION EVALUATOR (STAGE 2)")
    print("=" * 70)

    # Load shortlist (read-only; never modified).
    data = load_json(input_path)
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        print(f"ERROR: invalid shortlist file: {input_path}", file=sys.stderr)
        return 1
    jobs = data["jobs"]
    if not jobs:
        print("Shortlist is empty; nothing to do.")
        return 0
    print(f"\nLoaded {len(jobs)} jobs from {input_path}")

    # Load location preferences.
    config = load_json(config_path)
    if not isinstance(config, dict):
        print(f"ERROR: invalid config file: {config_path}", file=sys.stderr)
        return 1
    prefs = load_location_preferences(config)
    if not prefs["locations"] and not prefs["regions"]:
        print("WARNING: no location preferences configured; all evaluations will be uncertain.")
    print(f"Location preferences: locations={prefs['locations'] or '(none)'} "
          f"regions={prefs['regions'] or '(none)'}")

    descriptions_path = out_dir / "job_descriptions.json"
    report_path = out_dir / "description_download_report.json"
    evaluations_path = out_dir / "location_evaluations.json"

    # Load existing descriptions for caching.
    existing_desc: dict[str, dict[str, Any]] = {}
    existing = load_json(descriptions_path)
    if isinstance(existing, dict):
        for rec in existing.get("descriptions") or []:
            if isinstance(rec, dict):
                existing_desc[job_key(rec)] = rec

    # ---- Phase 1: download ----
    if args.skip_download:
        print("\nPHASE 1: DOWNLOADING DESCRIPTIONS — skipped (--skip-download)")
        descriptions = existing_desc
    else:
        descriptions = phase_download(
            jobs, args.workers, args.refresh, existing_desc,
            descriptions_path, report_path,
        )

    downloadable = {
        k: v for k, v in descriptions.items()
        if v.get("download_status") in ("success", "cached")
    }
    if not downloadable:
        print("\nNo successfully downloaded descriptions; nothing to evaluate.",
              file=sys.stderr)
        return 1

    # ---- Resolve AI configuration ----
    try:
        ai_config = resolve_ai_config(ROOT)
    except AIConfigError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        print("Cannot evaluate without the configured AI model.", file=sys.stderr)
        return 1

    client = AIClient(ai_config)

    # ---- Phase 2: sequential evaluation ----
    evaluations = phase_evaluate(
        jobs, downloadable, prefs, evaluations_path, args.reevaluate, client,
    )

    # ---- Exports ----
    paths = export_decisions(jobs, downloadable, evaluations, out_dir)

    # ---- Summary ----
    compatible = sum(1 for e in evaluations.values() if e.get("decision") == "compatible")
    incompatible = sum(1 for e in evaluations.values() if e.get("decision") == "incompatible")
    uncertain = sum(1 for e in evaluations.values()
                    if e.get("status") == "evaluated" and e.get("decision") == "uncertain")
    ai_errors = sum(1 for e in evaluations.values() if e.get("status") == "error")
    no_desc = sum(1 for e in evaluations.values() if e.get("status") == "no_description")

    n_evaluable = len(evaluable_count(descriptions))
    print(f"\n[{n_evaluable}/{n_evaluable}] Evaluation complete")
    print(f"\nCompatible: {compatible}")
    print(f"Incompatible: {incompatible}")
    print(f"Uncertain: {uncertain}")
    print(f"AI errors: {ai_errors}")
    if no_desc:
        print(f"Missing descriptions: {no_desc}")

    print("\nOutput files:")
    print(f"  - {descriptions_path}")
    print(f"  - {report_path}")
    print(f"  - {evaluations_path}")
    print(f"  - {paths['approved']}")
    print(f"  - {paths['rejected']}")
    print(f"  - {paths['review']}")
    print("\n" + "=" * 70)
    print("Stage 2 complete. Review location_review.json for uncertain/error cases.")
    print("=" * 70)
    return 0


def evaluable_count(descriptions: dict[str, dict[str, Any]]) -> list[str]:
    return [k for k, v in descriptions.items()
            if v.get("download_status") in ("success", "cached")]


if __name__ == "__main__":
    sys.exit(main())
