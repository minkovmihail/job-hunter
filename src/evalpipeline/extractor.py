"""HTML -> text job-description extraction.

Takes the raw HTML of a job page and returns (text, method). Extraction
methods, in priority order: json-ld, platform:* selectors, microdata,
container, generic-body, block-render (no-bs4 fallback), meta-description.

bs4/lxml remain optional: if unavailable, the regex-based passes still work
(graceful degradation, exactly as before the package split).
"""
from __future__ import annotations

import html as html_lib
import json
import re
from typing import Any

MAX_DESCRIPTION_CHARS = 60000
MIN_DESCRIPTION_CHARS = 40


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
