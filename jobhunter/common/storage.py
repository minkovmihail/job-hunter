"""Shared storage: deterministic job evaluation, SQLite storage, export.

Generic pipeline logic used by every collector: filter evaluation, dedup
key, SQLite upsert, and shortlist export. Keyword matching is title +
employer only (RemoteJobDaily's direct-text search semantics); location
and category are separate filters.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def dedup_key(job: dict[str, Any]) -> str:
    sid = job.get("source_id")
    url = (job.get("url") or "").strip().rstrip("/")
    value = (
        f"id:{sid}" if sid
        else (f"url:{url}" if url else
              "fallback:" + "|".join(str(job.get(k) or "").strip().lower()
                                     for k in ("title", "company", "location")))
    )
    return hashlib.sha256(value.encode()).hexdigest()


def parse_posted(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def evaluate(job: dict[str, Any], cfg: dict[str, Any],
             now: datetime | None = None,
             index_match_ids: set[str] | None = None,
             index_match_urls: set[str] | None = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    reasons: list[str] = []
    # Keyword search checks title + employer only; location and category
    # are separate UI filters, not keyword-search fields.
    hay = " ".join(str(job.get(k) or "") for k in ("title", "company")).casefold()
    inc = [str(x).casefold() for x in cfg.get("include_keywords", []) if str(x).strip()]
    source_id = job.get("source_id")
    index_match_id = source_id is not None and str(source_id) in (index_match_ids or set())
    job_url = str(job.get("url") or "").strip().rstrip("/")
    index_match_url = bool(job_url) and job_url in (index_match_urls or set())
    index_match = index_match_id or index_match_url
    if inc and not index_match and not any(x in hay for x in inc):
        reasons.append("no_include_keyword_match")
    exc = [str(x).casefold() for x in cfg.get("exclude_keywords", []) if str(x).strip()]
    hits = [x for x in exc if x in hay]
    if hits:
        reasons.append("excluded_keyword:" + ",".join(hits))
    company = str(job.get("company") or "").casefold()
    if any(str(x).casefold() in company for x in cfg.get("exclude_companies", []) if str(x).strip()):
        reasons.append("excluded_company")
    loc = str(job.get("location") or "").casefold()
    allowed = [str(x).casefold() for x in cfg.get("locations", []) if str(x).strip()]
    if allowed and not any(x in loc for x in allowed):
        reasons.append("location_not_allowed")
    regions = {str(x).casefold() for x in cfg.get("regions", [])}
    jobregions = {str(x).casefold() for x in job.get("regions", [])}
    if regions and "worldwide" not in jobregions and not regions.intersection(jobregions):
        reasons.append("region_not_allowed")
    for key, field, reason in [("categories", "category", "category_not_allowed"),
                               ("contract_types", "contract", "contract_not_allowed"),
                               ("seniority", "seniority", "seniority_not_allowed")]:
        allowed = {str(x).casefold() for x in cfg.get(key, [])}
        if allowed and str(job.get(field) or "").casefold() not in allowed:
            reasons.append(reason)
    minimum = cfg.get("minimum_salary_value")
    if minimum is not None and (job.get("salary_value") is None or float(job["salary_value"]) < float(minimum)):
        reasons.append("salary_below_minimum_or_unknown")
    age = cfg.get("posted_within_days")
    if age is not None:
        posted = parse_posted(job.get("posted_at"))
        if posted is None:
            reasons.append("posting_date_unknown")
        elif posted < now - timedelta(days=float(age)) or posted > now + timedelta(hours=24):
            reasons.append("outside_posting_age_window")
    return reasons


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, source TEXT NOT NULL, dedup_key TEXT NOT NULL, source_id TEXT, title TEXT, company TEXT, url TEXT, posted_at TEXT, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, job_json TEXT NOT NULL, UNIQUE(source,dedup_key))""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_jobs_posted ON jobs(posted_at)")
    db.commit()
    return db


def ingest(jobs: list[dict[str, Any]], cfg: dict[str, Any], path: Path,
           now: datetime | None = None,
           index_match_ids: set[str] | None = None,
           index_match_urls: set[str] | None = None,
           skip_evaluation: bool = False) -> dict[str, int]:
    """Store jobs in the database.
    
    When skip_evaluation=True, jobs are stored as-is (assumed already filtered
    by the collector). When False, jobs are evaluated and only passing jobs
    are stored.
    """
    now = now or datetime.now(timezone.utc)
    stamp = now.isoformat()
    db = connect(path)
    stats = {"received": len(jobs), "inserted": 0, "updated": 0, "passed": 0, "rejected": 0}
    try:
        for job in jobs:
            source = job.get("source", "remotejobdaily")
            key = dedup_key(job)
            
            if not skip_evaluation:
                reasons = evaluate(job, cfg, now, index_match_ids, index_match_urls)
                passed = not reasons
                if not passed:
                    stats["rejected"] += 1
                    continue
            
            old = db.execute("SELECT 1 FROM jobs WHERE source=? AND dedup_key=?",
                             (source, key)).fetchone()
            db.execute("""INSERT INTO jobs(source,dedup_key,source_id,title,company,url,posted_at,first_seen,last_seen,job_json)
            VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(source,dedup_key) DO UPDATE SET source_id=excluded.source_id,title=excluded.title,company=excluded.company,url=excluded.url,posted_at=excluded.posted_at,last_seen=excluded.last_seen,job_json=excluded.job_json""",
                       (source, key, job.get("source_id"), job.get("title"), job.get("company"), job.get("url"), job.get("posted_at"), stamp, stamp, json.dumps(job, ensure_ascii=False)))
            stats["updated" if old else "inserted"] += 1
            stats["passed"] += 1
        db.commit()
    finally:
        db.close()
    return stats


def shortlisted_jobs(db_path: Path) -> list[dict[str, Any]]:
    """All jobs in the database, newest-first.

    Read-only; the database is never modified (and a missing database is
    treated as empty). The job records are the exact normalized payloads
    stage 1 stored in ``job_json``. Only jobs that passed filters are stored.
    """
    if not Path(db_path).exists():
        return []
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute("SELECT job_json FROM jobs ORDER BY posted_at DESC,first_seen DESC").fetchall()
        return [json.loads(r["job_json"]) for r in rows]
    finally:
        db.close()


def export_shortlist(db_path: Path, out_path: Path) -> int:
    jobs = shortlisted_jobs(db_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(jobs, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return len(jobs)
