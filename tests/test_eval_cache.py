"""Tests for jobhunter.evalpipeline.cache: the SQLite-backed stage-2 caches.

Covers table creation, upsert/roundtrip semantics, missing-database
tolerance, and that the ``jobs`` table is never touched.
"""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from jobhunter.evalpipeline import cache


class TestStage2Cache(unittest.TestCase):
    def test_roundtrip_descriptions_and_evaluations(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "jobs.sqlite3"
            # Pre-existing jobs table (as stage 1 would have created it).
            db = sqlite3.connect(db_path)
            db.execute("CREATE TABLE jobs (source TEXT, source_id TEXT)")
            db.execute("INSERT INTO jobs VALUES ('devbg', '1')")
            db.commit()
            db.close()

            db = cache.connect(db_path)
            try:
                cache.save_descriptions(db, {
                    "id:1": {"download_status": "success",
                             "description_text": "Remote, worldwide."},
                    "id:2": {"download_status": "failed", "error_kind": "http_403"},
                })
                cache.save_evaluations(db, {
                    "id:1": {"status": "evaluated", "decision": "compatible"},
                })

                descs = cache.load_descriptions(db)
                evals = cache.load_evaluations(db)
            finally:
                db.close()

            self.assertEqual(descs["id:1"]["description_text"], "Remote, worldwide.")
            self.assertEqual(descs["id:2"]["error_kind"], "http_403")
            self.assertEqual(evals["id:1"]["decision"], "compatible")

            # Upsert replaces, never duplicates.
            db = cache.connect(db_path)
            try:
                cache.save_descriptions(db, {"id:1": {"download_status": "cached"}})
                self.assertEqual(len(cache.load_descriptions(db)), 2)
                self.assertEqual(cache.load_descriptions(db)["id:1"],
                                 {"download_status": "cached"})
                # The jobs table is untouched by cache operations.
                jobs = db.execute("SELECT source, source_id FROM jobs").fetchall()
            finally:
                db.close()
            self.assertEqual([tuple(r) for r in jobs], [("devbg", "1")])

    def test_reopen_persists_and_corrupt_rows_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "jobs.sqlite3"
            db = cache.connect(db_path)
            try:
                db.execute("INSERT INTO description_cache(job_key, record_json) "
                           "VALUES ('id:bad', 'not json')")
                cache.save_descriptions(db, {"id:1": {"download_status": "success"}})
            finally:
                db.close()

            # Reopening the same file: valid record survives, corrupt skipped.
            db = cache.connect(db_path)
            try:
                descs = cache.load_descriptions(db)
            finally:
                db.close()
            self.assertEqual(list(descs), ["id:1"])

    def test_missing_database_yields_empty_caches(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nope.sqlite3"
            self.assertEqual(cache.descriptions_from_db(missing), {})
            self.assertEqual(cache.evaluations_from_db(missing), {})

    def test_from_db_helpers_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "jobs.sqlite3"
            db = cache.connect(db_path)
            try:
                cache.save_descriptions(db, {"id:9": {"download_status": "success"}})
                cache.save_evaluations(db, {"id:9": {"status": "error"}})
            finally:
                db.close()
            self.assertEqual(
                cache.descriptions_from_db(db_path)["id:9"]["download_status"],
                "success")
            self.assertEqual(
                cache.evaluations_from_db(db_path)["id:9"]["status"], "error")


if __name__ == "__main__":
    unittest.main()
