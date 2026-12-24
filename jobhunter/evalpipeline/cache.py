"""SQLite-backed caches for the stage-2 evaluation pipeline.

The two stage-2 caches — downloaded descriptions (Phase 1) and AI
evaluations (Phase 2) — live in the same history database as the jobs
(``data/jobs.sqlite3``), in two extra tables. Only these cache tables are
written by stage 2; the ``jobs`` table is never touched.

Cache semantics are unchanged from the old JSON-file caches: descriptions
are keyed by ``job_key`` and reused when the URL is unchanged and the
downloader cache version matches; evaluations are keyed by ``job_key`` and
invalidated by description content hash + location config hash + profile
hash + prompt version.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

# Bumped when the record schema changes so stale cached records (written by
# older pipeline versions) are re-downloaded / re-evaluated instead of being
# trusted. v4: caches moved from JSON files into these SQLite tables.
STAGE2_CACHE_VERSION = 4


def connect(db_path: Path) -> sqlite3.Connection:
    """Open (creating if needed) the stage-2 cache tables. The ``jobs``
    table is untouched; only ``description_cache`` / ``evaluation_cache``
    are created here."""
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS description_cache (
        job_key TEXT PRIMARY KEY, record_json TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS evaluation_cache (
        job_key TEXT PRIMARY KEY, record_json TEXT NOT NULL)""")
    db.commit()
    return db


def _load_table(db: sqlite3.Connection, table: str) -> dict[str, dict[str, Any]]:
    rows = db.execute(f"SELECT job_key, record_json FROM {table}").fetchall()
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            rec = json.loads(row["record_json"])
        except (json.JSONDecodeError, TypeError):
            continue  # unreadable record: treat as absent
        if isinstance(rec, dict):
            out[row["job_key"]] = rec
    return out


def load_descriptions(db: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Cached download records, keyed by ``job_key``."""
    return _load_table(db, "description_cache")


def save_descriptions(db: sqlite3.Connection,
                      records: dict[str, dict[str, Any]]) -> None:
    """Upsert download records (one row per ``job_key``)."""
    db.executemany(
        """INSERT INTO description_cache(job_key, record_json) VALUES(?, ?)
           ON CONFLICT(job_key) DO UPDATE SET record_json=excluded.record_json""",
        [(key, json.dumps(rec, ensure_ascii=False))
         for key, rec in records.items()],
    )
    db.commit()


def load_evaluations(db: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Cached AI evaluation records, keyed by ``job_key``."""
    return _load_table(db, "evaluation_cache")


def evaluations_from_db(db_path: Path) -> dict[str, dict[str, Any]]:
    """Convenience: load the evaluation cache straight from a database
    file. A missing database or missing cache table yields ``{}``."""
    db_path = Path(db_path)
    if not db_path.exists():
        return {}
    try:
        db = connect(db_path)
    except sqlite3.Error:
        return {}
    try:
        return load_evaluations(db)
    finally:
        db.close()


def save_evaluations(db: sqlite3.Connection,
                     records: dict[str, dict[str, Any]]) -> None:
    """Upsert evaluation records (one row per ``job_key``)."""
    db.executemany(
        """INSERT INTO evaluation_cache(job_key, record_json) VALUES(?, ?)
           ON CONFLICT(job_key) DO UPDATE SET record_json=excluded.record_json""",
        [(key, json.dumps(rec, ensure_ascii=False))
         for key, rec in records.items()],
    )
    db.commit()


def descriptions_from_db(db_path: Path) -> dict[str, dict[str, Any]]:
    """Convenience: load the description cache straight from a database
    file. A missing database or missing cache table yields ``{}`` (the
    table is created on first save)."""
    db_path = Path(db_path)
    if not db_path.exists():
        return {}
    try:
        db = connect(db_path)
    except sqlite3.Error:
        return {}
    try:
        return load_descriptions(db)
    finally:
        db.close()
