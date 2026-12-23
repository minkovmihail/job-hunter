"""Generic ATS-embed recovery for shell job pages.

When the completeness guard flags an extraction as suspicious, the real
description usually lives in an embedded ATS widget that renders
client-side. Recovery is generic (no per-provider registry): collect ATS
URLs referenced by the shell page, fetch each, then do a second hop
through fetched ATS loader scripts to find the real embed URL. All
fetches are public content via the shared fetch primitive; access
restrictions are never bypassed.
"""
from __future__ import annotations

import re
import urllib.parse
from typing import Callable

from .completeness import ats_candidate_urls, extraction_suspicion

# Budget: keep recovery latency bounded on pathological pages.
MAX_RECOVERY_FETCHES = 8

# Query parameters on the original job URL that identify the job posting.
_JOB_ID_PARAM_RE = re.compile(
    r"^(?:gh_jid|jid|job_id|jobid|job|token|requisition_id|requisition|id)$",
    re.IGNORECASE,
)

# ATS loader scripts are JavaScript payloads containing the real embed URL
# (useful for hop 2), but their bodies are never accepted as descriptions —
# bodies that look like JS code are rejected while still scanned for URLs.
_JS_BODY_RE = re.compile(
    r"^\s*(?:var|let|const|window\.|document\.|!function|\(function|;\s*\()"
    r"|^\s*[A-Za-z_$][\w$]*\s*=\s*\{",
)
_JS_MARKER_RE = re.compile(
    r"\bfunction\s*\(|\bdocument\.|\bwindow\.|=>\s*[{]",
)

# Single-job embed endpoints (Greenhouse: ``embed/job_app?token=...``).
# Board/listing endpoints (``embed/job_board``) render a job LIST, which is
# not this job's description; they are only tried as a fallback.
_SINGLE_JOB_EMBED_RE = re.compile(r"job_app|/jobs?/", re.IGNORECASE)


def _looks_like_js_body(body: str) -> bool:
    """True when a fetched body is script code rather than an HTML page."""
    if not body:
        return True
    head = body[:4000]
    if _JS_BODY_RE.search(head):
        return True
    # An HTML page rarely contains this many JS markers.
    return len(_JS_MARKER_RE.findall(head)) >= 3


def _embed_preference(url: str) -> int:
    """Rank a candidate URL: single-job embeds first, everything else after.
    Prevents a board listing page from being picked over the real job page."""
    try:
        path = urllib.parse.urlparse(url).path
    except ValueError:
        return 1
    return 0 if _SINGLE_JOB_EMBED_RE.search(path) else 1

ExtractFn = Callable[[str], tuple[str, str]]
FetchFn = Callable[[str], str | None]


def find_job_id_candidates(job_url: str, shell_html: str = "") -> list[str]:
    """Numeric/alphanumeric job ids from the original URL's query parameters
    (``gh_jid=123`` etc.) and, as a fallback, ``gh_jid=`` patterns in the
    shell HTML. Order preserved, duplicates removed."""
    out: list[str] = []
    try:
        query = urllib.parse.urlparse(job_url or "").query
    except ValueError:
        query = ""
    for name, value in urllib.parse.parse_qsl(query, keep_blank_values=False):
        if _JOB_ID_PARAM_RE.match(name) and re.fullmatch(r"[A-Za-z0-9_-]{3,64}", value):
            out.append(value)
    for m in re.finditer(r"gh_jid[\"']?\s*[:=]\s*[\"']?([A-Za-z0-9_-]{3,64})",
                         shell_html or ""):
        out.append(m.group(1))
    return list(dict.fromkeys(out))


def _tokenized_variants(url: str, job_ids: list[str]) -> list[str]:
    """Fetch variants of a discovered ATS URL, best guesses first.

    ATS embed widgets address a single job via a query parameter
    (Greenhouse uses ``token=<job id>``), taken from the original job URL;
    the untokenized URL stays as a fallback."""
    if not job_ids:
        return [url]
    parsed = urllib.parse.urlparse(url)
    existing = dict(urllib.parse.parse_qsl(parsed.query))
    variants: list[str] = []
    for job_id in job_ids:
        for key in ("token", "job_id"):
            if existing.get(key) == job_id:
                continue
            params = dict(existing)
            params[key] = job_id
            variants.append(urllib.parse.urlunsplit((
                parsed.scheme, parsed.netloc, parsed.path,
                urllib.parse.urlencode(params), parsed.fragment)))
    variants.append(url)
    return variants


def _tokenized_single_job_variants(url: str, job_ids: list[str]) -> list[str]:
    """Tokenized variants for single-job embed endpoints only. Returns an
    empty list for URLs that are not single-job endpoints (e.g. a board
    listing page), so they are tried as-is via the final fallback."""
    try:
        path = urllib.parse.urlparse(url).path
    except ValueError:
        return []
    if not _SINGLE_JOB_EMBED_RE.search(path):
        return []
    return _tokenized_variants(url, job_ids)


def recover_description(shell_html: str, job_url: str,
                       fetch: FetchFn, extract: ExtractFn) -> tuple[str, str] | None:
    """Attempt to recover the real description of an ATS-embed shell page.

    ``fetch(url)`` returns the response body or None on failure;
    ``extract(html)`` returns ``(text, method)`` or raises ValueError.
    Returns ``(text, method)`` of the best (longest, non-suspicious)
    recovered description, or None when nothing usable was found.
    """
    job_ids = find_job_id_candidates(job_url, shell_html)
    candidates = sorted(ats_candidate_urls(shell_html), key=_embed_preference)
    if not candidates:
        return None

    fetched: dict[str, str] = {}  # url -> body, for the second hop
    budget = MAX_RECOVERY_FETCHES
    best: tuple[str, str] | None = None

    def try_url(url: str) -> None:
        nonlocal best, budget
        if budget <= 0:
            return
        budget -= 1
        try:
            body = fetch(url)
        except Exception:
            body = None
        if not body:
            return
        fetched[url] = body
        if _looks_like_js_body(body):
            # Loader script: keep its body for hop-2 URL discovery, but it
            # is code, not a description.
            return
        try:
            text, method = extract(body)
        except ValueError:
            return
        suspicious, _ = extraction_suspicion(body, text, method)
        if suspicious:
            return
        if best is None or len(text) > len(best[0]):
            best = (text, method)

    # Hop 1: ATS URLs referenced directly by the shell page, single-job
    # embed endpoints first. A board/listing page is only a fallback: when
    # it was the sole hit, continue to hop 2 before accepting it.
    fallback_best: tuple[str, str] | None = None
    for url in candidates:
        if budget <= 0:
            break
        prev_best = best
        try_url(url)
        if best is not None:
            if _embed_preference(url) == 0:
                return best  # single-job embed: definitive
            if prev_best is None:
                fallback_best = best  # board listing: keep as fallback
    if best is not None and fallback_best is None:
        return best

    # Hop 2: ATS URLs referenced inside the fetched content (loader JS
    # payloads embed the real widget URL as a bare string). Single-job
    # embed endpoints (with tokenized variants) are tried before
    # board/listing URLs, which are the final fallback.
    seen = set(candidates)
    ordered: list[str] = []

    def add(url: str) -> None:
        if url not in seen:
            seen.add(url)
            ordered.append(url)

    for body in fetched.values():
        for url in ats_candidate_urls(body):
            if _embed_preference(url) == 0:
                for variant in _tokenized_single_job_variants(url, job_ids):
                    add(variant)
            else:
                add(url)
    for url in ordered:
        if budget <= 0:
            break
        try_url(url)
        if best is not None and _embed_preference(url) == 0:
            return best
    if best is not None:
        return best
    return fallback_best