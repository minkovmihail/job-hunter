"""Pretty HTML report of stage-2 location-evaluation decisions.

Reads the ``location_approved.json`` / ``location_review.json`` /
``location_rejected.json`` decision files and renders a single self-contained
HTML page with three sections (Approved / Review / Rejected). Each section is
a table with one row per job:

  title (hyperlink to the job URL) | posted_at | company | source | category

The review table adds a final ``reason`` column (the job's ``review_reason``:
``uncertain``, an AI error, or a missing description).

Rows in every section are sorted by ``posted_at`` with newest on top; jobs
with an unparseable or missing timestamp sink to the bottom (tie-broken by
job URL for stability).

The page is self-contained (inline CSS, no external assets) and escapes every
value it renders. Writes are atomic like every other export in the pipeline.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Any

from jobhunter.common.json_io import now_iso

REPORT_FILENAME = "results.html"
_REPORT_TITLE = "Job Hunter — Job Evaluation Results"

# Sections in render order: (section key, heading, note shown under heading).
SECTIONS: tuple[tuple[str, str, str], ...] = (
    ("approved", "Approved", "Compatible on all checks — no location restrictions, language requirements or profile conflicts."),
    ("review", "Review", "Uncertain, AI errors, or missing descriptions — manual review."),
    ("rejected", "Rejected", "Incompatible — a location restriction, language requirement, or profile conflict."),
)


def _load_jobs(path: Path) -> list[dict[str, Any]]:
    """Load the ``jobs`` list from a decision JSON file (empty on problems)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"WARNING: report section skipped, file not found: {path}", file=sys.stderr)
        return []
    except (json.JSONDecodeError, OSError) as exc:
        print(f"WARNING: could not read {path}: {exc}", file=sys.stderr)
        return []
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        print(f"WARNING: invalid decision file (no 'jobs' list): {path}", file=sys.stderr)
        return []
    return [job for job in jobs if isinstance(job, dict)]


def _parse_posted_at(value: Any) -> datetime | None:
    """Parse a job's ``posted_at`` into an aware datetime (None if unusable)."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _sort_key(job: dict[str, Any]) -> tuple[int, float, str]:
    """Sort key: parsed timestamp newest-first, unparseable timestamps last."""
    parsed = _parse_posted_at(job.get("posted_at"))
    if parsed is None:
        return (1, 0.0, str(job.get("url") or ""))
    return (0, -parsed.timestamp(), str(job.get("url") or ""))


def _cell(job: dict[str, Any], field: str) -> str:
    value = job.get(field)
    text = str(value).strip() if value is not None else ""
    return escape(text) if text else "&mdash;"


def _title_cell(job: dict[str, Any]) -> str:
    title = job.get("title")
    title_text = str(title).strip() if title is not None else ""
    title_text = title_text or "(untitled)"
    url = job.get("url")
    url_text = str(url).strip() if url is not None else ""
    if not url_text:
        return escape(title_text)
    label = escape(title_text) if title_text else escape(url_text)
    return f'<a href="{escape(url_text, quote=True)}" target="_blank" rel="noopener noreferrer">{label}</a>'


def _posted_cell(job: dict[str, Any]) -> str:
    value = job.get("posted_at")
    text = str(value).strip() if value is not None else ""
    parsed = _parse_posted_at(value)
    display = parsed.strftime("%Y-%m-%d %H:%M") if parsed else (escape(text) if text else "&mdash;")
    return f"<td>{display}</td>"


def _reason_text(job: dict[str, Any]) -> str:
    """Reason column text: review_reason (review section) or decision_reason."""
    value = job.get("review_reason") or job.get("decision_reason")
    text = str(value).strip() if value is not None else ""
    return escape(text) if text else "&mdash;"


def _rows(jobs: list[dict[str, Any]], include_reason: bool) -> str:
    out: list[str] = []
    for job in sorted(jobs, key=_sort_key):
        reason = ""
        if include_reason:
            reason = _reason_text(job)
        out.append(
            "<tr>"
            f"<td class=\"job-title\">{_title_cell(job)}</td>"
            f"{_posted_cell(job)}"
            f"<td>{_cell(job, 'company')}</td>"
            f"<td>{_cell(job, 'source')}</td>"
            f"<td>{_cell(job, 'category')}</td>"
            + (f"<td class=\"reason\">{reason}</td>" if include_reason else "")
            + "</tr>"
        )
    if not out:
        out.append('<tr><td colspan="6" class="empty">No jobs</td></tr>')
    return "".join(out)


_PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
:root {{
  color-scheme: light dark;
  --bg: #f6f7f9; --card: #ffffff; --text: #1f2933; --muted: #6b7280;
  --border: #e5e7eb; --head-bg: #eef2f7; --link: #1d4ed8;
  --stripe: #fafbfc; --hover: #eef4ff;
  --green-bg: #e7f6ec; --green-fg: #1a7f37;
  --amber-bg: #fdf3e0; --amber-fg: #9a6700;
  --red-bg: #fdecec; --red-fg: #b42318;
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --bg: #111827; --card: #1f2937; --text: #e5e7eb; --muted: #9ca3af;
    --border: #374151; --head-bg: #263244; --link: #93c5fd;
    --stripe: #243044; --hover: #2a3b55;
    --green-bg: #14341f; --green-fg: #6ee7a0;
    --amber-bg: #3a2c0d; --amber-fg: #fcd34d;
    --red-bg: #3b1518; --red-fg: #fca5a5;
  }}
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0; padding: 24px;
  background: var(--bg); color: var(--text);
  font-family: system-ui, -apple-system, "Segoe UI", Roboto, Arial, sans-serif;
  font-size: 15px; line-height: 1.5;
}}
header {{ max-width: 1200px; margin: 0 auto 20px; }}
h1 {{ margin: 0 0 4px; font-size: 22px; }}
.meta {{ color: var(--muted); font-size: 13px; }}
.summary {{ display: flex; flex-wrap: wrap; gap: 10px; margin-top: 14px; }}
.badge {{
  padding: 4px 12px; border-radius: 999px; font-size: 13px; font-weight: 600;
  background: var(--card); border: 1px solid var(--border);
}}
.badge.approved {{ background: var(--green-bg); color: var(--green-fg); border-color: transparent; }}
.badge.review {{ background: var(--amber-bg); color: var(--amber-fg); border-color: transparent; }}
.badge.rejected {{ background: var(--red-bg); color: var(--red-fg); border-color: transparent; }}
section {{
  max-width: 1200px; margin: 0 auto 28px;
  background: var(--card); border: 1px solid var(--border); border-radius: 12px;
  overflow: hidden;
}}
h2 {{
  margin: 0; padding: 14px 18px; font-size: 17px;
  background: var(--head-bg); border-bottom: 1px solid var(--border);
}}
.count {{ font-weight: 500; color: var(--muted); }}
.note {{ margin: 2px 0 0; font-size: 13px; font-weight: 400; color: var(--muted); }}
.table-wrap {{ overflow-x: auto; }}
table {{ width: 100%; border-collapse: collapse; }}
th, td {{ padding: 10px 14px; text-align: left; vertical-align: top; }}
th {{
  position: sticky; top: 0;
  background: var(--head-bg); color: var(--muted);
  font-size: 12px; text-transform: uppercase; letter-spacing: 0.04em;
  border-bottom: 1px solid var(--border); white-space: nowrap;
}}
tbody tr:nth-child(even) {{ background: var(--stripe); }}
tbody tr:hover {{ background: var(--hover); }}
tbody td {{ border-bottom: 1px solid var(--border); }}
tbody tr:last-child td {{ border-bottom: none; }}
td.job-title {{ min-width: 220px; font-weight: 500; }}
td a {{ color: var(--link); text-decoration: none; }}
td a:hover {{ text-decoration: underline; }}
td.reason {{ white-space: nowrap; color: var(--muted); }}
td.empty {{ text-align: center; color: var(--muted); font-style: italic; padding: 18px; }}
</style>
</head>
<body>
<header>
  <h1>Job Hunter &mdash; Job Evaluation Results</h1>
  <p class="meta">Generated {generated_at} &middot; {total} jobs total</p>
  <div class="summary">
    <span class="badge approved">Approved: {n_approved}</span>
    <span class="badge review">Review: {n_review}</span>
    <span class="badge rejected">Rejected: {n_rejected}</span>
  </div>
</header>
{sections}
</body>
</html>
"""

_SECTION_TEMPLATE = """<section id="{key}">
  <h2>{heading} <span class="count">({count})</span>
  <p class="note">{note}</p></h2>
  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th>Title</th>
          <th>Posted At</th>
          <th>Company</th>
          <th>Source</th>
          <th>Category</th>{reason_th}
        </tr>
      </thead>
      <tbody>
{rows}
      </tbody>
    </table>
  </div>
</section>"""


def _build_html(sections_data: list[tuple[str, list[dict[str, Any]]]],
                generated_at: str) -> str:
    counts = {key: len(jobs) for key, jobs in sections_data}
    total = sum(counts.values())
    chunks: list[str] = []
    for key, jobs in sections_data:
        heading = next(h for k, h, _ in SECTIONS if k == key)
        note = next(n for k, _, n in SECTIONS if k == key)
        # Reason column everywhere (approved/rejected show the decision
        # reason; review shows the review reason).
        include_reason = True
        chunks.append(_SECTION_TEMPLATE.format(
            key=key,
            heading=heading,
            count=len(jobs),
            note=note,
            reason_th="\n          <th>Reason</th>" if include_reason else "",
            rows=_rows(jobs, include_reason),
        ))
    return _PAGE_TEMPLATE.format(
        title=_REPORT_TITLE,
        generated_at=escape(generated_at),
        total=total,
        n_approved=counts["approved"],
        n_review=counts["review"],
        n_rejected=counts["rejected"],
        sections="\n".join(chunks),
    )


def write_html_report(out_dir: Path,
                      approved_path: Path | None = None,
                      review_path: Path | None = None,
                      rejected_path: Path | None = None) -> Path:
    """Render results.html from the three decision JSON files in ``out_dir``.

    Decision files default to ``location_approved.json`` /
    ``location_review.json`` / ``location_rejected.json`` inside ``out_dir``
    (legacy names kept: the AI verdict now covers location + language +
    profile fit). Missing or unreadable files render as empty sections (with
    a warning on stderr) instead of failing the report. The write is atomic
    and returns the report path.
    """
    out_dir = Path(out_dir)
    approved_path = approved_path or out_dir / "location_approved.json"
    review_path = review_path or out_dir / "location_review.json"
    rejected_path = rejected_path or out_dir / "location_rejected.json"

    sections_data = [
        ("approved", _load_jobs(approved_path)),
        ("review", _load_jobs(review_path)),
        ("rejected", _load_jobs(rejected_path)),
    ]
    html = _build_html(sections_data, now_iso())

    report_path = out_dir / REPORT_FILENAME
    report_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = report_path.with_suffix(report_path.suffix + ".tmp")
    tmp.write_text(html, encoding="utf-8")
    tmp.replace(report_path)
    return report_path
