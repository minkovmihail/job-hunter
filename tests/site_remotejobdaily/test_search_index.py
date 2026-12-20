import json
import unittest
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from remotejobdaily.search_index import decode_delta_base36, hits_for_prefix, matching_job_keys
from remotejobdaily.source import extract_dataset

class SearchIndexTests(unittest.TestCase):
    def test_base36_delta_decode(self):
        self.assertEqual(decode_delta_base36("1,1, a"), [1, 2, 12])

    def test_angular_index_decodes_to_posting_ids(self):
        shard = json.loads((ROOT / "data/raw/remotejobdaily/an_snapshot.json").read_text())
        ids = hits_for_prefix(shard, "angular")
        self.assertTrue(ids)
        self.assertIn(2147, ids)
        self.assertTrue(all(isinstance(x, int) and x >= 0 for x in ids))

    def test_matching_job_keys_preserves_jobs_without_numeric_ids(self):
        jobs = [{"source_id": None, "url": "https://example.com/angular", "raw": {
            "t": "Angular Engineer", "e": "Example", "u": "https://example.com/angular"
        }}]
        ids, urls = matching_job_keys(jobs, ["angular"], ROOT / "data/raw/remotejobdaily/shards")
        self.assertEqual(ids, set())
        self.assertEqual(urls, {"https://example.com/angular"})

    def test_snapshot_contains_expected_angular_job(self):
        html = (ROOT / "data/raw/remotejobdaily/jobs_snapshot.html").read_text()
        data = extract_dataset(html)
        job = next(j for j in data["jobs"] if j.get("n") == 2147)
        self.assertIn("Angular", job["t"])

if __name__ == "__main__":
    unittest.main()
