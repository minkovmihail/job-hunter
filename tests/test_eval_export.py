"""Tests for jobhunter.evalpipeline.export: approved/rejected/review classification."""
import unittest

from evalpipeline_support import classify_jobs, job_key, make_job, sha256_text


class TestExports(unittest.TestCase):
    def _setup(self):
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

    def test_classification_split(self):
        jobs, descriptions, evaluations = self._setup()
        sections = classify_jobs(jobs, descriptions, evaluations)
        self.assertEqual(len(sections["approved"]), 1)
        self.assertEqual(len(sections["rejected"]), 1)
        self.assertEqual(len(sections["review"]), 2)  # uncertain + AI error
        # Original metadata preserved
        self.assertEqual(sections["approved"][0]["source_id"], "1")
        self.assertEqual(sections["approved"][0]["company"], "Acme")
        # Description attached
        self.assertIn("description_text", sections["approved"][0])
        # Review reasons present
        reasons = {r["source_id"]: r["review_reason"] for r in sections["review"]}
        self.assertEqual(reasons["3"], "uncertain")
        self.assertEqual(reasons["4"], "AI down")

    def test_combined_verdict_rejection_reason(self):
        """A job rejected by the language check lands in rejected with a
        decision_reason naming the failing check."""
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
        sections = classify_jobs([job], descriptions, evaluations)
        self.assertEqual(len(sections["rejected"]), 1)
        reason = sections["rejected"][0]["decision_reason"]
        self.assertIn("language", reason)
        self.assertIn("German required", reason)
        self.assertNotIn("location", reason)  # compatible checks not listed

    def test_uncertain_subdecision_goes_to_review_with_reason(self):
        job = make_job("6")
        evaluations = {job_key(job): {
            "job_key": job_key(job), "status": "evaluated",
            "decision": "uncertain",
            "location": {"decision": "compatible", "reasoning": "ok"},
            "language": {"decision": "uncertain",
                         "reasoning": "ambiguous language"},
            "profile_fit": {"decision": "compatible", "reasoning": "ok"},
        }}
        sections = classify_jobs([job], {}, evaluations)
        self.assertEqual(len(sections["review"]), 1)
        reason = sections["review"][0]["review_reason"]
        self.assertIn("language", reason)
        self.assertIn("ambiguous language", reason)

    def test_record_keeps_own_source(self):
        """Multi-source DB input: each record keeps its own 'source' field."""
        jobs = [make_job("1"), make_job("2")]
        sections = classify_jobs(jobs, {}, {})
        # Both jobs are unevaluated -> review.
        self.assertEqual(len(sections["review"]), 2)
        self.assertEqual(len(sections["approved"]), 0)
        for record in sections["review"]:
            self.assertEqual(record["source"], "remotejobdaily")


if __name__ == "__main__":
    unittest.main()
