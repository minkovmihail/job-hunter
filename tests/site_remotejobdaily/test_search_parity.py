"""Regression tests for exact RemoteJobDaily website search parity.

The website's search JS (embedded in data/raw/remotejobdaily/jobs_snapshot.html
and verified byte-identical to the live site) defines the exact semantics:

  fold(s)        = s.toLowerCase().normalize("NFKD").replace(/[\\u0300-\\u036f]/g, "")
  terms(q)       = fold(q).split(/[^a-z0-9+#.]+/) -> strip leading/trailing dots
                   -> drop empty + stop words -> dedupe (order kept)
  shardName(w)   = first 2 chars, non-[a-z0-9] -> "_"; pad "_" if length != 2
  wordHits(w)    = empty for len(w) < 2; else every indexed word where
                   word.startsWith(w), decoding comma-separated base36 deltas
  matchQ(j, ws)  = ws.every(w => j.k.includes(w) || (j.n !== undefined &&
                   sets[i].has(j.n)))   where j.k = fold(t + " " + e)
  apply()        = all jobs passing matchQ (default UI state: no other filters)

These tests pin each behavior with synthetic data so they are deterministic
and independent of the live site.
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from remotejobdaily.search_index import (
    decode_delta_base36,
    fold,
    hits_for_prefix,
    matching_job_keys,
    query_tokens,
    search_jobs,
    shard_name,
)
from remotejobdaily.source import load_snapshot

SHARD_DIR = ROOT / "data/raw/remotejobdaily/shards"
SNAPSHOT = ROOT / "data/raw/remotejobdaily/jobs_snapshot.html"
SIMULATOR = ROOT / "scripts" / "collectors" / "remotejobdaily" / "site_search_sim.js"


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


def write_shard(directory, name, words):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.json").write_text(
        json.dumps(words), encoding="utf-8"
    )


class FoldTests(unittest.TestCase):
    """Site: NFKD + lowercase + remove only U+0300-U+036F (not every Mn)."""

    def test_lowercase_and_acute_accents(self):
        self.assertEqual(fold("CAFÉ"), "cafe")
        self.assertEqual(fold("Développeur"), "developpeur")

    def test_nfkd_expansion_ellipsis(self):
        # NFKD expands U+2026 to three dots; the old NFD fold kept "…".
        self.assertEqual(fold("junior…senior"), "junior...senior")

    def test_nfkd_expansion_nbsp_and_fullwidth(self):
        self.assertEqual(fold("a\u00a0b"), "a b")
        self.assertEqual(fold("\uff08x\uff09"), "(x)")

    def test_nfkd_ligature(self):
        self.assertEqual(fold("\ufb01le"), "file")

    def test_only_0300_to_036f_marks_removed(self):
        # U+0483 is a combining mark (Mn) OUTSIDE the removed range: the site
        # keeps it, the old NFD+all-Mn fold wrongly removed it.
        self.assertEqual(fold("a\u0483"), "a\u0483")

    def test_base_letters_untouched(self):
        self.assertEqual(fold("Ærø β tester"), "ærø β tester")


class QueryTokenTests(unittest.TestCase):
    """Site terms(): split on [^a-z0-9+#.]+, strip edge dots, drop stop words, dedupe."""

    def test_stop_words_removed(self):
        self.assertEqual(query_tokens("a job for remote engineers"), ["job", "remote", "engineers"])
        self.assertEqual(query_tokens("the of and"), [])

    def test_plus_hash_dot_kept_inside_tokens(self):
        self.assertEqual(query_tokens("api+ui"), ["api+ui"])
        self.assertEqual(query_tokens("c++ developer"), ["c++", "developer"])
        self.assertEqual(query_tokens("c# .net"), ["c#", "net"])

    def test_leading_trailing_dots_stripped(self):
        self.assertEqual(query_tokens(".net core.."), ["net", "core"])
        self.assertEqual(query_tokens("..."), [])

    def test_dedupe_keeps_first_occurrence_order(self):
        self.assertEqual(query_tokens("python Python PYTHON react"), ["python", "react"])

    def test_case_and_accents_folded(self):
        self.assertEqual(query_tokens("RÉACT"), ["react"])
        self.assertEqual(query_tokens("PyThOn"), ["python"])

    def test_multi_word_order_preserved(self):
        self.assertEqual(query_tokens("senior react developer"), ["senior", "react", "developer"])


class ShardNameTests(unittest.TestCase):
    """Site shardName(): 2 chars, non-alnum -> '_', pad '_' when short."""

    def test_two_letter_shards(self):
        self.assertEqual(shard_name("angular"), "an")
        self.assertEqual(shard_name("react"), "re")
        self.assertEqual(shard_name("python"), "py")

    def test_one_char_token_padded(self):
        self.assertEqual(shard_name("r"), "r_")
        self.assertEqual(shard_name("a"), "a_")

    def test_punctuation_prefixes(self):
        self.assertEqual(shard_name(".net"), "_n")
        self.assertEqual(shard_name("#c"), "_c")
        self.assertEqual(shard_name("+"), "__")


class IndexDecodingTests(unittest.TestCase):
    """Posting-ID reconstruction from comma-separated base36 deltas."""

    def test_delta_decoding(self):
        self.assertEqual(decode_delta_base36("1,1, a"), [1, 2, 12])
        self.assertEqual(decode_delta_base36("2,1,1"), [2, 3, 4])

    def test_round_trip_with_encoder(self):
        ids = [2, 5, 9, 100, 1000]
        self.assertEqual(decode_delta_base36(encode_ids(ids)), ids)

    def test_prefix_matching(self):
        shard = {"angular": encode_ids([1, 3, 6]), "angularjs": encode_ids([4, 9]), "advanced": encode_ids([6, 13])}
        hits = hits_for_prefix(shard, "angular")
        self.assertEqual(hits, {1, 3, 4, 6, 9})
        self.assertNotIn(13, hits)

    def test_real_an_shard_contains_angular_ids(self):
        shard = json.loads((ROOT / "data/raw/remotejobdaily/an_snapshot.json").read_text())
        ids = hits_for_prefix(shard, "angular")
        self.assertIn(2147, ids)


class SearchSemanticsTests(unittest.TestCase):
    """matchQ semantics on synthetic jobs/shards."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.shards = Path(self.tmp.name)
        # synthetic index: "designer" and "designsystem" live under shard "de"
        write_shard(self.shards, "de", {
            "designer": encode_ids([10]),
            "designsystem": encode_ids([11]),
            "database": encode_ids([12]),
        })
        # synthetic index: "reactive" under shard "re"
        write_shard(self.shards, "re", {"reactive": encode_ids([20])})
        self.jobs = [
            # n=10: title has no keyword; index word "designer" matches prefix "design"
            {"n": 10, "t": "Senior Builder", "e": "Acme", "u": "https://x/10", "l": "Berlin"},
            # n=11: indexed word "designsystem" matches prefix "design"
            {"n": 11, "t": "Systems Analyst", "e": "Acme", "u": "https://x/11", "l": "Berlin"},
            # n=12: indexed word "database" must NOT match "design"
            {"n": 12, "t": "DBA", "e": "Acme", "u": "https://x/12", "l": "Berlin"},
            # n=20: indexed "reactive" matches prefix "reac"
            {"n": 20, "t": "Ops", "e": "Acme", "u": "https://x/20", "l": "Berlin"},
            # no n: matches only via title/company substring
            {"t": "React Specialist", "e": "NoId Co", "u": "https://x/noid", "l": "Berlin"},
            # keyword appears ONLY in location -> must not match
            {"n": 30, "t": "Engineer", "e": "Acme", "u": "https://x/30", "l": "React Land"},
        ]

    def tearDown(self):
        self.tmp.cleanup()

    def test_prefix_match_via_index(self):
        hits = search_jobs({"jobs": self.jobs}, self.shards, "design")
        self.assertEqual({j.get("n") for j in hits}, {10, 11})

    def test_and_across_tokens(self):
        # "design reactive": n=10 matches design but not reactive; nothing matches both via index
        hits = search_jobs({"jobs": self.jobs}, self.shards, "design reactive")
        self.assertEqual(hits, [])
        # a job matching both via title/company does match
        jobs = self.jobs + [{"n": 40, "t": "Design Reactive Engineer", "e": "Acme", "u": "https://x/40"}]
        hits = search_jobs({"jobs": jobs}, self.shards, "design reactive")
        self.assertEqual([j.get("n") for j in hits], [40])

    def test_no_false_positive_from_other_fields(self):
        hits = search_jobs({"jobs": self.jobs}, self.shards, "react")
        # n=30 has "React" only in the location field -> must NOT match.
        self.assertNotIn(30, {j.get("n") for j in hits})
        # n=20 matches via the index word "reactive"; the n-less "React
        # Specialist" job matches via its title.
        self.assertEqual({j.get("n") for j in hits if j.get("n") is not None}, {20})

    def test_one_char_token_never_matches_via_index(self):
        # "z" is a single char: site wordHits returns empty, and no title/company
        # contains "z", so nothing may match.
        hits = search_jobs({"jobs": self.jobs}, self.shards, "z")
        self.assertEqual(hits, [])

    def test_one_char_token_matches_only_via_title_company(self):
        # "q" appears in a title: single-char tokens match via j.k substring only.
        jobs = self.jobs + [{"n": 50, "t": "Query Engineer", "e": "Acme", "u": "https://x/50"}]
        hits = search_jobs({"jobs": jobs}, self.shards, "q")
        self.assertEqual([j.get("n") for j in hits], [50])

    def test_jobs_without_id_match_only_via_title_company(self):
        hits = search_jobs({"jobs": self.jobs}, self.shards, "react")
        self.assertEqual([j.get("t") for j in hits if j.get("n") is None], ["React Specialist"])

    def test_title_company_substring_is_a_search_field(self):
        # "specia" is a prefix of "Specialist" in the title: direct substring match.
        hits = search_jobs({"jobs": self.jobs}, self.shards, "specia")
        self.assertEqual([j.get("t") for j in hits], ["React Specialist"])

    def test_stop_word_only_query_returns_all_jobs(self):
        hits = search_jobs({"jobs": self.jobs}, self.shards, "the of and")
        self.assertEqual(len(hits), len(self.jobs))

    def test_empty_query_returns_all_jobs(self):
        self.assertEqual(len(search_jobs({"jobs": self.jobs}, self.shards, "")), len(self.jobs))


class MatchingJobKeysTests(unittest.TestCase):
    """matching_job_keys: OR across configured queries, IDs + URLs, no-n jobs kept."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.shards = Path(self.tmp.name)
        write_shard(self.shards, "an", {"angular": encode_ids([100])})
        write_shard(self.shards, "re", {"react": encode_ids([200])})
        self.jobs = [
            {"source_id": "100", "url": "https://x/100", "raw": {"n": 100, "t": "Angular Dev", "e": "A", "u": "https://x/100"}},
            {"source_id": "200", "url": "https://x/200", "raw": {"n": 200, "t": "React Dev", "e": "B", "u": "https://x/200"}},
            {"source_id": None, "url": "https://x/noid", "raw": {"t": "Angular Without Id", "e": "C", "u": "https://x/noid"}},
        ]

    def tearDown(self):
        self.tmp.cleanup()

    def test_or_across_queries_and_id_url_extraction(self):
        ids, urls = matching_job_keys(self.jobs, ["angular", "react"], self.shards)
        self.assertEqual(ids, {"100", "200"})
        self.assertEqual(urls, {"https://x/100", "https://x/200", "https://x/noid"})

    def test_single_query(self):
        ids, urls = matching_job_keys(self.jobs, ["react"], self.shards)
        self.assertEqual(ids, {"200"})
        self.assertEqual(urls, {"https://x/200"})

    def test_job_without_id_still_contributes_url(self):
        ids, urls = matching_job_keys(
            [self.jobs[2]], ["angular"], self.shards
        )
        self.assertEqual(ids, set())
        self.assertEqual(urls, {"https://x/noid"})


@unittest.skipUnless(shutil.which("node") and SNAPSHOT.exists(), "node or snapshot unavailable")
class SiteParityTests(unittest.TestCase):
    """End-to-end parity: Python impl vs faithful reimplementation of the site JS.

    The simulator (scripts/collectors/remotejobdaily/site_search_sim.js) mirrors the site's fold/terms/
    shardName/wordHits/matchQ exactly and runs against the SAME snapshot and
    local shards. Parity is verified at the posting-ID SET level, not just counts.
    """

    QUERIES = ["angular", "react", "python", "api+ui", "c++ developer", "c# .net",
               "design", "python developer", "the of and", "réact", "junior…senior", "a", "r"]

    def test_set_level_parity_with_site_js(self):
        proc = subprocess.run(
            ["node", str(SIMULATOR), str(SNAPSHOT), str(SHARD_DIR), *self.QUERIES],
            capture_output=True, text=True, check=True,
        )
        site_results = {r["query"]: r for r in json.loads(proc.stdout)}
        data = load_snapshot(SNAPSHOT)
        for query in self.QUERIES:
            with self.subTest(query=query):
                expected = site_results[query]
                hits = search_jobs({"jobs": data["jobs"]}, SHARD_DIR, query)
                py_ids = sorted(j["n"] for j in hits if j.get("n") is not None)
                py_no_n = sorted(str(j.get("t", "")) for j in hits if j.get("n") is None)
                self.assertEqual(py_ids, expected["ids"], f"posting-ID set mismatch for {query!r}")
                self.assertEqual(py_no_n, sorted(expected["no_n_titles"]), f"no-ID job mismatch for {query!r}")


if __name__ == "__main__":
    unittest.main()
