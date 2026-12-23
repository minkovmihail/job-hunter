"""Shared skills-aware keyword matching for collectors.

Collectors whose site search covers more than title + company (e.g. the
jsgurujobs and dev.bg searches, which also match skills and description
text) use this as the deterministic include-keyword gate: the shared
:func:`jobhunter.common.storage.evaluate` only searches title + company,
so a skills-only keyword hit must not be rejected by it.
"""
from __future__ import annotations

from typing import Any


def keyword_matches(job: dict[str, Any], keywords: list[str]) -> bool:
    """True when any configured keyword appears in title/company/skills.

    Mirrors the site's own search semantics (free text over title,
    company, skills, description). Used as the deterministic include-keyword
    gate by collectors whose site search covers skills, so jobs collected
    via a keyword search are not rejected just because the shared
    evaluate() only looks at title + company.
    """
    hay = " ".join(
        str(job.get(k) or "") for k in ("title", "company")
    ).casefold()
    skills = " ".join(str(s) for s in job.get("skills") or []).casefold()
    for keyword in keywords:
        needle = str(keyword).strip().casefold()
        if needle and (needle in hay or needle in skills):
            return True
    return False