import unittest
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from remotejobdaily.search_index import decode_delta_base36, matching_job_keys

class SearchIndexTests(unittest.TestCase):
    def test_base36_delta_decode(self):
        self.assertEqual(decode_delta_base36("1,1, a"), [1, 2, 12])

    def test_matching_job_keys_preserves_jobs_without_numeric_ids(self):
        jobs = [{"source_id": None, "url": "https://example.com/angular", "raw": {
            "t": "Angular Engineer", "e": "Example", "u": "https://example.com/angular"
        }}]
        ids, urls = matching_job_keys(jobs, ["angular"], ROOT / "data/raw/remotejobdaily/shards")
        self.assertEqual(ids, set())
        self.assertEqual(urls, {"https://example.com/angular"})

if __name__ == "__main__":
    unittest.main()
