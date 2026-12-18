#!/usr/bin/env python3
"""
Second-stage location evaluator: independent from the update_jobs.py pipeline.

Reads the existing shortlist, downloads the detailed job descriptions
concurrently (ThreadPoolExecutor), saves them, and then evaluates each
description sequentially with the AI model configured in opencode.json.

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
import json
import os
import random
import re
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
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
    "job-hunter-location-evaluator/0.1 "
    "(+personal research; contact: local user)"
)

DOWNLOAD_TIMEOUT = 30
MAX_RETRIES = 2
RETRY_BACKOFF = 1.5  # seconds; multiplied per attempt with jitter
PER_DOMAIN_WORKERS = 2
MAX_DESCRIPTION_CHARS = 60000
MIN_DESCRIPTION_CHARS = 40

AI_TIMEOUT = 300
AI_MAX_RETRIES = 1  # one controlled retry on malformed/failed response
AI_MAX_TOKENS = 2048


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
# AI client (OpenAI-compatible endpoint from opencode.json)
# ---------------------------------------------------------------------------

class AIConfigError(Exception):
    pass


def resolve_ai_config(root: Path) -> dict[str, Any]:
    """Resolve the AI model/endpoint from the project's opencode.json.

    No API key is invented or hardcoded: keys are only picked up from an
    environment variable for the selected provider if one exists.
    """
    cfg_path = root / "opencode.json"
    cfg = load_json(cfg_path)
    if not isinstance(cfg, dict):
        raise AIConfigError(f"Could not read AI configuration from {cfg_path}")

    providers = cfg.get("providers") or {}
    agents = cfg.get("agents") or cfg.get("agent") or {}
    build_agent = agents.get("build") or {}
    model_ref = build_agent.get("model")
    if not model_ref or "/" not in model_ref:
        raise AIConfigError(
            "No build-agent model configured in opencode.json (agents.build.model)"
        )
    provider_id, model_id = model_ref.split("/", 1)

    provider = providers.get(provider_id)
    if not isinstance(provider, dict):
        raise AIConfigError(f"Provider '{provider_id}' not found in opencode.json")

    settings = provider.get("settings") or {}
    base_url = str(settings.get("baseURL") or settings.get("base_url") or "").rstrip("/")
    if not base_url:
        raise AIConfigError(
            f"Provider '{provider_id}' has no baseURL configured; the script only "
            "supports OpenAI-compatible endpoints declared in opencode.json"
        )
    if not base_url.startswith(("http://", "https://")):
        raise AIConfigError(f"Provider '{provider_id}' baseURL is not an http(s) URL")

    api_key_env = settings.get("apiKey") or settings.get("api_key")
    api_key = None
    if isinstance(api_key_env, str) and api_key_env.startswith("{env:"):
        api_key = os.environ.get(api_key_env[5:-1])
    elif isinstance(api_key_env, str) and api_key_env:
        api_key = api_key_env  # literal key declared in config (rare)

    return {
        "provider": provider_id,
        "model": model_id,
        "base_url": base_url,
        "api_key": api_key,
        "model_ref": model_ref,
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

    Endpoint and model come exclusively from opencode.json (see resolve_ai_config).
    """

    def __init__(self, config: dict[str, Any]):
        self.config = config

    def chat(self, system: str, user: str, max_tokens: int = AI_MAX_TOKENS) -> str:
        payload = {
            "model": self.config["model"],
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens,
            "temperature": 0.0,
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
            with urllib.request.urlopen(req, timeout=AI_TIMEOUT) as resp:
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


def extract_description(html: str) -> tuple[str, str]:
    """Extract the main job description from a job page.

    Returns (text, method). Raises ValueError when no meaningful description
    can be found. Never returns navigation-only or cookie-notice content as a
    valid description: the caller must enforce a minimum length.
    """
    if not html or not html.strip():
        raise ValueError("Empty HTML content")

    candidates: list[tuple[str, str]] = []  # (text, method)

    # 1. JSON-LD JobPosting structured data (common on job boards).
    #    Must run BEFORE script/style blocks are stripped.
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
        nodes = data if isinstance(data, list) else [data]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            graph = node.get("@graph")
            if isinstance(graph, list):
                nodes.extend(x for x in graph if isinstance(x, dict))
            if str(node.get("@type", "")).lower().find("jobposting") == -1:
                continue
            desc = node.get("description")
            if isinstance(desc, str) and desc.strip():
                candidates.append((_clean_text(desc), "json-ld"))

    # Remove comments and script/style blocks for the HTML-based passes.
    cleaned = _COMMENT_RE.sub(" ", html)
    cleaned = _SCRIPT_STYLE_RE.sub(" ", cleaned)

    # 2. Well-known description containers by id/class.
    #    Strip nav/footer/aside/form blocks inside them first.
    container_patterns = [
        r'<(article|div|section|main)\b[^>]*(?:id|class)\s*=\s*"[^"]*(?:job-?description|description|job-?details|jobad|job-content|content|posting|detail)[^"]*"[^>]*>(.*?)</\1\s*>',
    ]
    for pattern in container_patterns:
        for m in re.finditer(pattern, cleaned, re.IGNORECASE | re.DOTALL):
            body = _NAV_KEYWORD_BLOCK_RE.sub(" ", m.group(2))
            text = _render_block(body)
            if text:
                candidates.append((text, "container"))

    # 3. Generic block-level rendering of the whole body with nav/footer/aside
    #    removed entirely (tags AND content), so cookie notices and site
    #    navigation are never mistaken for the job description.
    body_m = re.search(r"<body\b[^>]*>(.*)</body\s*>", cleaned, re.IGNORECASE | re.DOTALL)
    body = body_m.group(1) if body_m else cleaned
    body = _CHROME_BLOCK_RE.sub(" ", body)
    body = _BLOCK_TAGS.sub(" ", body)
    candidates.append((_render_block(body), "block-render"))

    best_text = ""
    best_method = ""
    best_len = 0
    for text, method in candidates:
        # Prefer structured data when it is present.
        score = len(text)
        if method == "json-ld" and text:
            score += 10000
        if score > best_len:
            best_len = score
            best_text = text
            best_method = method

    best_text = best_text.strip()
    if len(best_text) < MIN_DESCRIPTION_CHARS or _looks_like_page_chrome(best_text):
        raise ValueError(
            f"No meaningful description found (extracted {len(best_text)} chars"
            + (", page appears to be cookie/consent content" if _looks_like_page_chrome(best_text) else "")
            + ")"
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


def download_url(url: str, timeout: int = DOWNLOAD_TIMEOUT,
                 opener: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Fetch a URL with retries and backoff. Returns a result dict; never raises
    for HTTP/network failures (they are reported in the dict)."""
    result: dict[str, Any] = {
        "final_url": None,
        "http_status": None,
        "content_type": None,
        "html": None,
        "error": None,
        "retries": 0,
    }
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        result["error"] = f"invalid URL: {url!r}"
        return result

    opener = opener or urllib.request.urlopen
    last_exc: Exception | None = None
    for attempt in range(MAX_RETRIES + 1):
        req = urllib.request.Request(url, headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })
        try:
            with opener(req, timeout=timeout) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                body = resp.read()
                content_type = resp.headers.get("Content-Type", "")
                final_url = resp.geturl() if hasattr(resp, "geturl") else url
            result["http_status"] = status
            result["content_type"] = content_type
            result["final_url"] = final_url
            if status and 400 <= int(status) < 500:
                # Client errors (4xx, incl. 403/429 blocks) are not retried and
                # never circumvented; the job is simply reported as unavailable.
                result["error"] = f"HTTP {status}"
                return result
            result["html"] = decode_response_body(body, content_type)
            result["error"] = None
            return result
        except urllib.error.HTTPError as exc:
            result["http_status"] = exc.code
            result["final_url"] = url
            if 400 <= exc.code < 500:
                # Blocked / not found: do not retry, do not circumvent.
                result["error"] = f"HTTP {exc.code}"
                return result
            last_exc = exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            last_exc = exc

        if attempt < MAX_RETRIES:
            result["retries"] = attempt + 1
            time.sleep(RETRY_BACKOFF * (attempt + 1) + random.uniform(0, 0.5))

    result["error"] = f"{type(last_exc).__name__}: {last_exc}" if last_exc else "unknown failure"
    return result


def download_job(job: dict[str, Any], throttle: DomainThrottle,
                 opener: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Download and extract the description for one job. Returns a record that
    preserves the full original job metadata. Never raises."""
    record: dict[str, Any] = dict(job)
    record["download_status"] = "failed"
    record["http_status"] = None
    record["extraction_method"] = None
    record["download_error"] = None
    record["downloaded_at"] = None
    record["content_hash"] = None

    url = str(job.get("url") or "").strip()
    if not url:
        record["download_error"] = "no URL in job record"
        return record

    domain = urllib.parse.urlparse(url).netloc.lower()
    throttle.acquire(domain)
    try:
        fetched = download_url(url, opener=opener)
    finally:
        throttle.release(domain)

    record["http_status"] = fetched["http_status"]
    record["final_url"] = fetched["final_url"] or url
    if fetched["error"]:
        record["download_error"] = fetched["error"]
        return record

    content_type = fetched["content_type"] or ""
    html_text = fetched["html"] or ""
    if "html" not in content_type.lower() and "xml" not in content_type.lower() \
            and not html_text.lstrip().startswith("<"):
        record["download_error"] = f"non-HTML response (Content-Type: {content_type or 'unknown'})"
        return record

    try:
        text, method = extract_description(html_text)
    except ValueError as exc:
        record["download_error"] = f"extraction failed: {exc}"
        return record

    if len(text.strip()) < MIN_DESCRIPTION_CHARS:
        record["download_error"] = (
            f"description too short or navigation-only ({len(text.strip())} chars)"
        )
        return record

    record["description_text"] = text
    record["extraction_method"] = method
    record["download_status"] = "success"
    record["content_hash"] = sha256_text(text)
    record["downloaded_at"] = now_iso()
    record.pop("download_error", None)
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
        emit(f"[{n}/{len(jobs)}] Downloading {label(job)}")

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

        record = download_job(job, throttle, opener=opener)
        record["cache_hit"] = False
        return record

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(worker, job) for job in jobs]
        for fut in as_completed(futures):
            record = fut.result()
            results[job_key(record)] = record

    # Merge with previously successful descriptions so a failed re-download
    # never overwrites a good cached one.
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
        })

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
        "jobs": report_entries,
    }
    write_json_atomic(report_path, report_payload)

    emit(f"\n[{len(jobs)}/{len(jobs)}] Download complete")
    emit(f"\nSuccessful: {success}")
    emit(f"Cached (reused): {cached}")
    emit(f"Failed: {failed}")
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
    """One AI evaluation with a single controlled retry. Raises AIError when
    the model output cannot be used."""
    user_prompt = build_user_prompt(job, prefs, description)
    last_error: Exception | None = None
    for attempt in range(AI_MAX_RETRIES + 1):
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
