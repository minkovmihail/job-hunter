"""Regression tests for search-index shard refresh semantics.

Bug this guards: the remotejobdaily collector used to reuse cached shards
from previous runs (``ensure_query_shards`` skipped any shard whose file
already existed). The site's word index grows as new jobs are posted, so a
stale cache silently dropped keyword matches for new jobs — runs returned
yesterday's keyword results instead of today's. Deleting /data/raw "fixed"
it by forcing a re-download. Collectors must now refresh everything on every
run, regardless of cached data from previous runs.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jobhunter.remotejobdaily.search_index import ensure_query_shards, matching_job_keys

# Delta-encoding used by the site's index (same as tests/remotejobdaily helpers).
BASE36_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"


def encode_ids(ids):
    """Encode ascending posting IDs the way the site's index does (base36 deltas)."""
    out = []
    prev = 0
    for i in sorted(ids):
        delta = i - prev
        s = ""
        while delta:
            s = BASE36_DIGITS[delta % 36] + s
            delta //= 36
        out.append(s or "0")
        prev = i
    return ",".join(out)


def fake_fetch(url, **kwargs):
    """Minimal fetch_text stand-in: returns a JSON object body for shard URLs."""
    return json.dumps({"angular": encode_ids([1])})


class EnsureQueryShardsRefreshTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.shard_dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_cached_shard_is_reused_without_refresh(self):
        """Default (refresh=False) keeps the old cache-friendly behavior."""
        (self.shard_dir / "an.json").write_text(
            json.dumps({"angular": encode_ids([5])}), encoding="utf-8"
        )
        with patch("jobhunter.remotejobdaily.search_index.fetch_text") as fetch:
            ensure_query_shards("angular", self.shard_dir)
        fetch.assert_not_called()
        self.assertEqual(
            json.loads((self.shard_dir / "an.json").read_text()),
            {"angular": encode_ids([5])},
        )

    def test_refresh_true_redownloads_over_stale_cache(self):
        """The bug fix: refresh=True must re-download even when a cached shard exists."""
        (self.shard_dir / "an.json").write_text(
            json.dumps({"angular": encode_ids([5])}), encoding="utf-8"
        )
        with patch("jobhunter.remotejobdaily.search_index.fetch_text", side_effect=fake_fetch) as fetch:
            ensure_query_shards("angular", self.shard_dir, refresh=True)
        fetch.assert_called_once()
        # The stale cache content was replaced by the fresh download.
        self.assertEqual(
            json.loads((self.shard_dir / "an.json").read_text()),
            {"angular": encode_ids([1])},
        )

    def test_refresh_true_writes_atomically_via_tmp(self):
        """A partial/failed download must never corrupt an existing shard."""
        path = self.shard_dir / "an.json"
        path.write_text(json.dumps({"angular": encode_ids([5])}), encoding="utf-8")

        def exploding_fetch(url, **kwargs):
            raise RuntimeError("network down")

        with patch("jobhunter.remotejobdaily.search_index.fetch_text", side_effect=exploding_fetch):
            with self.assertRaises(RuntimeError):
                ensure_query_shards("angular", self.shard_dir, refresh=True)
        # Previous content preserved; no leftover .tmp file.
        self.assertEqual(json.loads(path.read_text()), {"angular": encode_ids([5])})
        self.assertFalse((self.shard_dir / "an.tmp").exists())

    def test_matching_job_keys_forwards_refresh(self):
        """matching_job_keys(refresh=True) must not trust pre-existing shards."""
        jobs = [
            {"source_id": "1", "url": "https://x/1",
             "raw": {"n": 1, "t": "Angular Dev", "e": "Co", "u": "https://x/1"}},
        ]
        # Stale cache: "angular" exists but does NOT list posting 1.
        (self.shard_dir / "an.json").write_text(
            json.dumps({"angular": encode_ids([999])}), encoding="utf-8"
        )
        # Fresh download lists posting 1.
        with patch("jobhunter.remotejobdaily.search_index.fetch_text",
                   side_effect=lambda url, **kw: json.dumps({"angular": encode_ids([1])})):
            ids, _ = matching_job_keys(jobs, ["angular"], self.shard_dir, refresh=True)
        self.assertEqual(ids, {"1"})


if __name__ == "__main__":
    unittest.main()
