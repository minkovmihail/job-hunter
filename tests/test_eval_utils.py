"""Tests for jobhunter.evalpipeline.utils: shortlist reading, JSON I/O, job keys."""
import json
import tempfile
import unittest
from pathlib import Path

from evalpipeline_support import make_job

from jobhunter.evalpipeline import utils


class TestShortlistReading(unittest.TestCase):
    def test_load_shortlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shortlist.json"
            jobs = [make_job("1"), make_job("2")]
            path.write_text(json.dumps({
                "source": "remotejobdaily", "generated_at": "now",
                "count": 2, "jobs": jobs,
            }))
            data = utils.load_json(path)
            self.assertIsInstance(data, dict)
            self.assertEqual(len(data["jobs"]), 2)
            self.assertEqual(data["jobs"][0]["source_id"], "1")

    def test_missing_shortlist(self):
        self.assertIsNone(utils.load_json(Path("/nonexistent/shortlist.json")))

    def test_job_key_source_id_and_url_fallback(self):
        job = make_job("42")
        self.assertEqual(utils.job_key(job), "id:42")
        no_id = make_job(source_id=None)
        self.assertEqual(utils.job_key(no_id), f"url:{no_id['url']}")

    def test_job_key_url_fallback_normalized(self):
        job = make_job(source_id=None, url="https://x.com/j/1/")
        self.assertEqual(utils.job_key(job), "url:https://x.com/j/1")


if __name__ == "__main__":
    unittest.main()