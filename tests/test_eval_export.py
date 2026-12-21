"""Tests for jobhunter.evalpipeline.export: approved/rejected/review JSON export."""
import json
import tempfile
import unittest
from pathlib import Path

from evalpipeline_support import export_decisions, job_key, make_job, sha256_text


class TestExports(unittest.TestCase):
    def _setup(self, tmp):
        jobs = [make_job("1"), make_job("2"), make_job("3"), make_job("4")]
        descriptions = {}
        for job in jobs:
            descriptions[job_key(job)] = {
                **job, "download_status": "success",
                "description_text": "Remote, worldwide.",
                "content_hash": sha256_text("Remote, worldwide."),
            }
        evaluations = {
            job_key(jobs[0]): {"job_key": job_key(jobs[0]), "status": "evaluated",
                               "decision": "compatible"},
            job_key(jobs[1]): {"job_key": job_key(jobs[1]), "status": "evaluated",
                               "decision": "incompatible"},
            job_key(jobs[2]): {"job_key": job_key(jobs[2]), "status": "evaluated",
                               "decision": "uncertain"},
            job_key(jobs[3]): {"job_key": job_key(jobs[3]), "status": "error",
                               "decision": None, "error": "AI down"},
        }
        return jobs, descriptions, evaluations

    def test_export_split(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            jobs, descriptions, evaluations = self._setup(tmp)
            paths = export_decisions(jobs, descriptions, evaluations, out)
            approved = json.loads(paths["approved"].read_text())
            rejected = json.loads(paths["rejected"].read_text())
            review = json.loads(paths["review"].read_text())
        self.assertEqual(approved["count"], 1)
        self.assertEqual(rejected["count"], 1)
        self.assertEqual(review["count"], 2)  # uncertain + AI error
        # Original metadata preserved
        self.assertEqual(approved["jobs"][0]["source_id"], "1")
        self.assertEqual(approved["jobs"][0]["company"], "Acme")
        # Description attached
        self.assertIn("description_text", approved["jobs"][0])
        # Review reasons present
        reasons = {r["source_id"]: r["review_reason"] for r in review["jobs"]}
        self.assertEqual(reasons["3"], "uncertain")
        self.assertEqual(reasons["4"], "AI down")

    def test_shortlist_never_modified(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            shortlist = out / "shortlist.json"
            jobs = [make_job("1")]
            shortlist.write_text(json.dumps({"jobs": jobs}))
            before = shortlist.read_text()
            export_decisions(jobs, {}, {}, out)
            self.assertEqual(shortlist.read_text(), before)


if __name__ == "__main__":
    unittest.main()