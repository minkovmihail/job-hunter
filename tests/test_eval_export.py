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

    def test_combined_verdict_rejection_reason(self):
        """A job rejected by the language check lands in rejected with a
        decision_reason naming the failing check."""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            job = make_job("5")
            descriptions = {job_key(job): {
                **job, "download_status": "success",
                "description_text": "German C1 required.",
                "content_hash": sha256_text("German C1 required."),
            }}
            evaluations = {job_key(job): {
                "job_key": job_key(job), "status": "evaluated",
                "decision": "incompatible",
                "location": {"decision": "compatible", "reasoning": "ok"},
                "language": {"decision": "incompatible",
                             "reasoning": "German required"},
                "profile_fit": {"decision": "compatible", "reasoning": "ok"},
            }}
            paths = export_decisions([job], descriptions, evaluations, out)
            rejected = json.loads(paths["rejected"].read_text())
        self.assertEqual(rejected["count"], 1)
        reason = rejected["jobs"][0]["decision_reason"]
        self.assertIn("language", reason)
        self.assertIn("German required", reason)
        self.assertNotIn("location", reason)  # compatible checks not listed

    def test_uncertain_subdecision_goes_to_review_with_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            job = make_job("6")
            evaluations = {job_key(job): {
                "job_key": job_key(job), "status": "evaluated",
                "decision": "uncertain",
                "location": {"decision": "compatible", "reasoning": "ok"},
                "language": {"decision": "uncertain",
                             "reasoning": "ambiguous language"},
                "profile_fit": {"decision": "compatible", "reasoning": "ok"},
            }}
            paths = export_decisions([job], {}, evaluations, out)
            review = json.loads(paths["review"].read_text())
        self.assertEqual(review["count"], 1)
        reason = review["jobs"][0]["review_reason"]
        self.assertIn("language", reason)
        self.assertIn("ambiguous language", reason)

    def test_no_payload_level_source(self):
        """Multi-source DB input: decision payloads carry no payload-level
        'source' field; each job record keeps its own 'source'."""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            jobs = [make_job("1"), make_job("2")]
            paths = export_decisions(jobs, {}, {}, out)
            approved = json.loads(paths["approved"].read_text())
            review = json.loads(paths["review"].read_text())
        self.assertNotIn("source", approved)
        self.assertNotIn("source", review)
        # Each record preserves its own source field.
        for record in approved["jobs"] + review["jobs"]:
            self.assertEqual(record["source"], "remotejobdaily")


if __name__ == "__main__":
    unittest.main()