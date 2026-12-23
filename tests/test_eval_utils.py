"""Tests for jobhunter.common: JSON I/O, job keys."""
import unittest

from evalpipeline_support import make_job

from jobhunter.common import jobs as jobs_mod

# The shared helpers are re-exported through the support module so the
# individual test files keep working after the helper move to common/.
job_key = jobs_mod.job_key


class TestJobKeys(unittest.TestCase):
    def test_job_key_source_id_and_url_fallback(self):
        job = make_job("42")
        self.assertEqual(job_key(job), "id:42")
        no_id = make_job(source_id=None)
        self.assertEqual(job_key(no_id), f"url:{no_id['url']}")

    def test_job_key_url_fallback_normalized(self):
        job = make_job(source_id=None, url="https://x.com/j/1/")
        self.assertEqual(job_key(job), "url:https://x.com/j/1")


if __name__ == "__main__":
    unittest.main()
