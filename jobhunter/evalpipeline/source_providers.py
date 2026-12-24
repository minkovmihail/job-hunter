"""Source-specific description providers for the stage-2 download phase.

Some sources publish their HTML pages only behind a bot wall, but expose an
official public agent API instead. jobgether.com is exactly that case: the
HTML site is Cloudflare-protected (plain fetches get 403), while the
official public MCP server at ``/astroapi/ai/mcp`` (no auth, plain JSON-RPC
2.0) serves the full offer text via its ``getJob`` tool — plain text or
Markdown, never HTML. ``get_description_from_source()`` consults the
registry before any HTML download, so Cloudflare-blocked sources are served
from their sanctioned API instead.

Providers never raise for source-level problems: they return
``ProviderOutcome(success=False)`` with an error kind that is never in
``PERMANENT_FAILURE_KINDS``, so a provider hiccup falls through to the
normal download path (and temporary failures are retried on later runs).
Failures are diagnosed, never bypassed: the MCP endpoint is public and
unauthenticated by design; access restrictions are never circumvented.
"""
from __future__ import annotations

import json
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable

from jobhunter.common.http import (
    DOWNLOAD_CONNECT_TIMEOUT,
    DomainThrottle,
    FetchError,
    fetch_response,
)

from .extractor import (
    MAX_DESCRIPTION_CHARS,
    MIN_DESCRIPTION_CHARS,
    _looks_like_page_chrome,
)

# Official public JSON-RPC 2.0 MCP server (documented at jobgether.com/llms.txt;
# robots.txt allows the /astroapi/ai/* agent endpoints). No auth, no session;
# edge rate limits are generous (240 req/min) versus this pipeline's volume.
JOBGETHER_MCP_URL = "https://jobgether.com/astroapi/ai/mcp"

# Error kinds for provider failures. Deliberately NOT in
# PERMANENT_FAILURE_KINDS: they must stay retryable on later runs.
PROVIDER_HTTP_KIND = "source_api_http_error"
PROVIDER_MISSING_OFFER_KIND = "source_api_missing_offer"
PROVIDER_EXTRACT_KIND = "source_api_extract_failed"

# Ordered sections of a getJob offer, as shown on the offer page.
_JOBGETHER_SECTION_LABELS = (
    ("summary", "Summary"),
    ("description", None),  # the full description; no extra label
    ("responsibilities", "Responsibilities"),
    ("qualifications", "Qualifications"),
    ("languages", "Languages"),
    ("skills", "Skills"),
    ("softSkills", "Soft skills"),
)


@dataclass
class ProviderOutcome:
    """Result of one provider run: success text + method, or failure kind."""

    success: bool
    text: str | None = None
    method: str | None = None
    error_kind: str | None = None
    error: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


class SourceDescriptionProvider:
    """One source's description provider. Subclasses override ``source``
    (the job ``source`` value) and ``fetch_description()``."""

    source: str = ""

    def fetch_description(self, job: dict[str, Any],
                          throttle: DomainThrottle,
                          opener: Callable[..., Any] | None
                          ) -> ProviderOutcome:
        raise NotImplementedError


class JobgetherMcpProvider(SourceDescriptionProvider):
    """Fetches the full offer text from jobgether's official public MCP API.

    The offer id is taken from the job record (stage 1 stores it as
    ``source_id``) or parsed from the ``/offer/<id>-<slug>`` URL. The
    description is assembled from the offer's own sections (summary,
    description, responsibilities, ...) so the AI sees the same content as
    on the page, without the HTML chrome.
    """

    source = "jobgether"

    def fetch_description(self, job: dict[str, Any],
                          throttle: DomainThrottle,
                          opener: Callable[..., Any] | None
                          ) -> ProviderOutcome:
        offer_id = _jobgether_offer_id(job)
        if not offer_id:
            return ProviderOutcome(
                success=False,
                error_kind=PROVIDER_MISSING_OFFER_KIND,
                error=(f"no jobgether offer id in job record "
                       f"(source_id={job.get('source_id')!r}, "
                       f"url={job.get('url')!r})"),
            )

        payload = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "getJob", "arguments": {"id": offer_id}},
        })
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        domain = urllib.parse.urlparse(JOBGETHER_MCP_URL).netloc.lower()
        throttle.acquire(domain)
        try:
            fetched = fetch_response(
                JOBGETHER_MCP_URL,
                timeout=DOWNLOAD_CONNECT_TIMEOUT,
                opener=opener,
                headers=headers,
                data=payload.encode("utf-8"),
            )
        except FetchError as exc:
            # Temporary (429/5xx/timeout/network) or permanent HTTP failure:
            # not cached as permanent; the HTML path stays as fallback.
            return ProviderOutcome(
                success=False,
                error_kind=PROVIDER_HTTP_KIND,
                error=f"jobgether MCP fetch failed: {exc}",
            )
        finally:
            throttle.release(domain)

        try:
            envelope = json.loads(fetched.text)
        except ValueError:
            return ProviderOutcome(
                success=False,
                error_kind=PROVIDER_HTTP_KIND,
                error="jobgether MCP response is not valid JSON",
            )
        if not isinstance(envelope, dict):
            return ProviderOutcome(
                success=False,
                error_kind=PROVIDER_HTTP_KIND,
                error="jobgether MCP response is not a JSON object",
            )

        result = envelope.get("result")
        if not isinstance(result, dict):
            rpc_error = envelope.get("error")
            detail = (rpc_error.get("message") if isinstance(rpc_error, dict)
                      else str(rpc_error or "no result"))
            return ProviderOutcome(
                success=False,
                error_kind=PROVIDER_HTTP_KIND,
                error=f"jobgether MCP error: {detail}",
            )

        # Tool-level error (e.g. closed/unknown offer): isError=true.
        if result.get("isError"):
            return ProviderOutcome(
                success=False,
                error_kind=PROVIDER_MISSING_OFFER_KIND,
                error=_mcp_error_text(result),
            )

        content = result.get("content")
        if not isinstance(content, list):
            return ProviderOutcome(
                success=False,
                error_kind=PROVIDER_EXTRACT_KIND,
                error="jobgether getJob result has no content list",
            )
        text_parts = [str(c.get("text") or "") for c in content
                      if isinstance(c, dict) and c.get("type") == "text"]
        body = "\n".join(p for p in text_parts if p.strip())
        if not body.strip():
            return ProviderOutcome(
                success=False,
                error_kind=PROVIDER_EXTRACT_KIND,
                error="jobgether getJob returned no text content",
            )

        try:
            offer = json.loads(body)
        except ValueError:
            # Not JSON: treat the raw text as the description as-is.
            offer = None
        if not isinstance(offer, dict):
            return ProviderOutcome(
                success=False,
                error_kind=PROVIDER_EXTRACT_KIND,
                error="jobgether getJob payload is not a JSON object",
            )

        text = _assemble_offer_text(offer)
        if not text:
            return ProviderOutcome(
                success=False,
                error_kind=PROVIDER_MISSING_OFFER_KIND,
                error="jobgether getJob offer has no usable text sections",
            )
        if len(text) < MIN_DESCRIPTION_CHARS:
            return ProviderOutcome(
                success=False,
                error_kind=PROVIDER_EXTRACT_KIND,
                error=(f"assembled description too short "
                       f"({len(text)} chars)"),
            )
        if _looks_like_page_chrome(text):
            return ProviderOutcome(
                success=False,
                error_kind=PROVIDER_EXTRACT_KIND,
                error="assembled description looks like page chrome",
            )
        if len(text) > MAX_DESCRIPTION_CHARS:
            text = text[:MAX_DESCRIPTION_CHARS]

        return ProviderOutcome(
            success=True,
            text=text,
            method="source-api:getJob",
            details={"offer_id": offer_id, "source_api": "jobgether-mcp"},
        )


def _jobgether_offer_id(job: dict[str, Any]) -> str:
    """Offer id from the job record: ``source_id`` first, else the URL.

    Stage 1 stores the API id as ``source_id``; the URL form is
    ``https://jobgether.com/offer/<id>-<slug>`` (the id is a 24-char hex
    string followed by a dash).
    """
    source_id = str(job.get("source_id") or "").strip()
    if source_id:
        return source_id
    url = str(job.get("url") or "").strip()
    m = urllib.parse.urlparse(url)
    if m.netloc.lower().endswith("jobgether.com"):
        parts = [p for p in m.path.split("/") if p]
        if parts and parts[0] == "offer" and len(parts) > 1:
            slug = parts[1]
            head, sep, _tail = slug.partition("-")
            if sep and head:
                return head
    return ""


def _mcp_error_text(result: dict[str, Any]) -> str:
    """Human-readable message from an isError MCP tool result."""
    content = result.get("content")
    if isinstance(content, list):
        for c in content:
            if isinstance(c, dict) and c.get("type") == "text":
                text = str(c.get("text") or "").strip()
                if text:
                    try:
                        parsed = json.loads(text)
                    except ValueError:
                        return text
                    if isinstance(parsed, dict) and parsed.get("error"):
                        return str(parsed["error"])
                    return text
    return "jobgether getJob tool error"


def _assemble_offer_text(offer: dict[str, Any]) -> str:
    """Join an offer's text sections into one description (page order).

    Each section becomes a ``## Label`` block; the full ``description``
    section keeps its own Markdown formatting. Missing/empty sections are
    skipped. Values are plain text or Markdown, never HTML.
    """
    parts: list[str] = []
    for key, label in _JOBGETHER_SECTION_LABELS:
        value = offer.get(key)
        if isinstance(value, list):
            value = "\n".join(f"- {str(item).strip()}" for item in value
                              if str(item).strip())
        elif not isinstance(value, str):
            value = "" if value is None else str(value)
        value = value.strip()
        if not value:
            continue
        parts.append(f"## {label}\n{value}" if label else value)
    return "\n\n".join(parts).strip()


_PROVIDERS: tuple[SourceDescriptionProvider, ...] = (JobgetherMcpProvider(),)
_PROVIDERS_BY_SOURCE: dict[str, SourceDescriptionProvider] = {
    p.source: p for p in _PROVIDERS if p.source
}


def get_provider(source: str) -> SourceDescriptionProvider | None:
    """The provider registered for a job ``source``, or None."""
    return _PROVIDERS_BY_SOURCE.get(str(source or "").strip())


def get_description_from_source(job: dict[str, Any],
                                throttle: DomainThrottle,
                                opener: Callable[..., Any] | None = None,
                                ) -> ProviderOutcome | None:
    """Consult the source's provider before any HTML download.

    Returns the provider's outcome, or None when the job has no registered
    provider (the caller then downloads the HTML page as usual).
    """
    provider = get_provider(job.get("source"))
    if provider is None:
        return None
    return provider.fetch_description(job, throttle, opener)
