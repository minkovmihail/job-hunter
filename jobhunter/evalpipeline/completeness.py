"""Completeness guard: decide whether extracted text is plausibly a real
job description, plus generic ATS-embed URL detection.

Some employer job pages are thin shells: the real description is rendered
client-side by an embedded ATS (Greenhouse, Lever, Ashby, ...). Extraction
can still "succeed" on such a page and return marketing/hero text or a
"Loading..." placeholder. Silently accepting that text leads to wrong AI
evaluations (a restriction in the missing part is never seen). This module
provides the generic signals to flag such extractions as suspicious, so the
downloader can attempt ATS embed recovery (see :mod:`.recovery`) or route
the job to review instead of approving it.

The ATS detection here is deliberately generic: it matches well-known ATS
host suffixes in URLs referenced by the page (attributes and bare URLs),
with no per-provider knowledge.
"""
from __future__ import annotations

import re
import urllib.parse

# ATS host suffixes whose embeds commonly render job content client-side.
ATS_HOST_SUFFIXES = (
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "workable.com",
    "smartrecruiters.com",
    "rippling.com",
    "breezy.hr",
    "teamtailor.com",
    "personio.de",
    "personio.com",
    "myworkdayjobs.com",
)

# Extraction methods backed by structured/authoritative markup. A page whose
# description comes from JSON-LD, microdata or a known platform selector is
# trusted; heuristic passes are not.
_TRUSTED_METHODS = ("json-ld", "microdata")

# Lines typical of embed shells / loading placeholders.
_SHELL_LINE_RE = re.compile(
    r"^[ \t]*Jobs\b.{0,80}?\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}"
    r"|^[ \t]*Loading[ \t]*(?:\.{3}|…)[ \t]*$",
    re.MULTILINE,
)

# Bare and attribute-embedded URLs.
_BARE_URL_RE = re.compile(r"""https?://[^\s'"<>)\]]+""")
_ATTR_URL_RE = re.compile(
    r"""(?:src|href)\s*=\s*["']([^"']+)["']""", re.IGNORECASE
)
# A candidate embed URL must look job-related (path/query hints), so a bare
# ATS homepage or analytics URL is never fetched during recovery.
_JOB_PATH_RE = re.compile(
    r"embed|job|posting|widget|apply|board|career", re.IGNORECASE
)

# Thresholds for the suspicion heuristics.
LARGE_PAGE_BYTES = 30_000
SHORT_TEXT_CHARS = 1_500
ATS_SHORT_TEXT_CHARS = 2_500
SHELL_MARKER_WINDOW = 400


def is_ats_url(url: str) -> bool:
    """True when the URL's host is a known ATS host (or a subdomain of it)."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.netloc or "").lower().split(":")[0]
    if not host:
        return False
    return any(
        host == suffix or host.endswith("." + suffix)
        for suffix in ATS_HOST_SUFFIXES
    )


def find_ats_urls(html: str) -> list[str]:
    """All ATS-host URLs referenced by a page: attribute src/href values and
    bare URLs anywhere in the text (covers loader JS payloads). Order
    preserved, duplicates removed. Unfiltered by job-relatedness."""
    if not html:
        return []
    found: list[str] = []
    for match in _ATTR_URL_RE.finditer(html):
        found.append(match.group(1))
    found.extend(_BARE_URL_RE.findall(html))
    out: list[str] = []
    seen: set[str] = set()
    for url in found:
        url = url.strip()
        if url in seen or not is_ats_url(url):
            continue
        seen.add(url)
        out.append(url)
    return out


def ats_candidate_urls(html: str) -> list[str]:
    """ATS URLs that plausibly render a job posting (job-related path/query).
    Used as recovery fetch candidates; bare ATS homepages are excluded."""
    out: list[str] = []
    for url in find_ats_urls(html):
        try:
            parsed = urllib.parse.urlparse(url)
        except ValueError:
            continue
        if not parsed.path or parsed.path == "/":
            continue
        if _JOB_PATH_RE.search(parsed.path + "?" + (parsed.query or "")):
            out.append(url)
    return list(dict.fromkeys(out))


def _is_trusted_method(method: str | None) -> bool:
    method = (method or "").lower()
    return method in _TRUSTED_METHODS or method.startswith("platform:")


def extraction_suspicion(html: str, text: str,
                         method: str | None) -> tuple[bool, list[str]]:
    """Decide whether an extraction result is suspicious (likely page shell
    or truncated content rather than the real job description).

    Returns ``(suspicious, reasons)``. Signals:

    - ``shell_marker``: a "Jobs <name> <timestamp>" / "Loading..." placeholder
      line in the first lines of the extracted text.
    - ``tiny_text_on_large_page``: a large page yielded very little text —
      the content was clearly rendered somewhere else.
    - ``ats_embed_with_short_extraction``: the page references an ATS embed
      but the extracted text is short and the extraction method is a
      low-confidence heuristic pass.

    Trusted methods (json-ld, microdata, platform:*) are never suspicious.
    """
    if _is_trusted_method(method):
        return False, []
    reasons: list[str] = []
    text = text or ""
    head = text[:SHELL_MARKER_WINDOW]
    if _SHELL_LINE_RE.search(head):
        reasons.append("shell_marker")
    if len(html or "") > LARGE_PAGE_BYTES and len(text) < SHORT_TEXT_CHARS:
        reasons.append("tiny_text_on_large_page")
    if find_ats_urls(html) and len(text) < ATS_SHORT_TEXT_CHARS:
        reasons.append("ats_embed_with_short_extraction")
    return bool(reasons), reasons