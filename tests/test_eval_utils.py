"""Tests for jobhunter.common: shortlist reading, JSON I/O, job keys."""
import json
import tempfile
import unittest
from pathlib import Path

from evalpipeline_support import make_job

from jobhunter.common import jobs as jobs_mod
from jobhunter.common import json_io as json_io_mod

# The shared helpers are re-exported through the support module so the
# individual test files keep working after the helper move to common/.
load_json = json_io_mod.load_json
job_key = jobs_mod.job_key


class TestShortlistReading(unittest.TestCase):
    def test_load_shortlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shortlist.json"
            jobs = [make_job("1"), make_job("2")]
            path.write_text(json.dumps({
                "source": "remotejobdaily", "generated_at": "now",
                "count": 2, "jobs": jobs,
            }))
            data = load_json(path)
            self.assertIsInstance(data, dict)
            self.assertEqual(len(data["jobs"]), 2)
            self.assertEqual(data["jobs"][0]["source_id"], "1")

    def test_missing_shortlist(self):
        self.assertIsNone(load_json(Path("/nonexistent/shortlist.json")))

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
