"""Tests for jobhunter.evalpipeline.evaluate: sequential AI evaluation, caching,
restriction scenarios.

Mirrors the original test classes TestSequentialEvaluation and
TestRestrictionScenarios.
"""
import json
import tempfile
import unittest
from pathlib import Path

from evalpipeline_support import (
    AIError,
    FakeAI,
    job_key,
    load_location_preferences,
    make_job,
    phase_evaluate,
    sha256_text,
    valid_ai_response,
)


class TestSequentialEvaluation(unittest.TestCase):
    def setUp(self):
        self.jobs = [make_job(str(i), url=f"https://x.example.com/{i}")
                     for i in range(3)]
        self.descs = {}
        for job in self.jobs:
            self.descs[job_key(job)] = {
                **job, "download_status": "success",
                "description_text": "Remote role, open worldwide.",
                "content_hash": sha256_text("Remote role, open worldwide."),
            }
        self.prefs = load_location_preferences(
            {"locations": ["Remote"], "regions": ["Worldwide"]})

    def test_evaluations_are_sequential(self):
        ai_client = FakeAI([
            json.dumps(valid_ai_response("compatible")),
            json.dumps(valid_ai_response("incompatible")),
            json.dumps(valid_ai_response("compatible")),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            phase_evaluate(self.jobs, self.descs, self.prefs,
                           Path(tmp) / "ev.json", False, ai_client)
        self.assertEqual(len(ai_client.calls), 3)
        self.assertEqual(ai_client.max_concurrent, 1)  # never concurrent

    def test_ai_failure_not_marked_compatible(self):
        ai_client = FakeAI([AIError("endpoint down")] * 3)
        with tempfile.TemporaryDirectory() as tmp:
            results = phase_evaluate(self.jobs, self.descs, self.prefs,
                                     Path(tmp) / "ev.json", False, ai_client)
        for rec in results.values():
            self.assertEqual(rec["status"], "error")
            self.assertNotEqual(rec.get("decision"), "compatible")
            self.assertIn("error", rec)

    def test_malformed_json_retried_then_error(self):
        ai_client = FakeAI(["not json at all", "still not json"])
        with tempfile.TemporaryDirectory() as tmp:
            results = phase_evaluate(self.jobs[:1], self.descs, self.prefs,
                                     Path(tmp) / "ev.json", False, ai_client)
        rec = results[job_key(self.jobs[0])]
        self.assertEqual(rec["status"], "error")
        self.assertEqual(len(ai_client.calls), 2)  # one controlled retry

    def test_malformed_json_recovered_on_retry(self):
        ai_client = FakeAI(["broken", json.dumps(valid_ai_response("compatible"))])
        with tempfile.TemporaryDirectory() as tmp:
            results = phase_evaluate(self.jobs[:1], self.descs, self.prefs,
                                     Path(tmp) / "ev.json", False, ai_client)
        rec = results[job_key(self.jobs[0])]
        self.assertEqual(rec["status"], "evaluated")
        self.assertEqual(rec["decision"], "compatible")

    def test_evaluations_file_written(self):
        ai_client = FakeAI([json.dumps(valid_ai_response("compatible"))] * 3)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ev.json"
            phase_evaluate(self.jobs, self.descs, self.prefs, path, False, ai_client)
            data = json.loads(path.read_text())
        self.assertEqual(data["count"], 3)
        self.assertEqual(len(data["evaluations"]), 3)

    def test_repeated_runs_no_duplicate_evaluations(self):
        ai_client = FakeAI([json.dumps(valid_ai_response("compatible"))] * 3)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ev.json"
            first = phase_evaluate(self.jobs, self.descs, self.prefs,
                                   path, False, ai_client)
            # Second run: everything cached, no AI calls
            second = phase_evaluate(self.jobs, self.descs, self.prefs,
                                    path, False, ai_client)
            data = json.loads(path.read_text())
        self.assertEqual(len(data["evaluations"]), 3)
        self.assertTrue(all(r.get("cache_hit") for r in second.values()))

    def test_reevaluate_forces_new_calls(self):
        ai_client = FakeAI([json.dumps(valid_ai_response("compatible"))] * 3)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ev.json"
            phase_evaluate(self.jobs, self.descs, self.prefs, path, False, ai_client)
            first_call_count = len(ai_client.calls)
            ai_client.responses = [json.dumps(valid_ai_response("compatible"))] * 3
            phase_evaluate(self.jobs, self.descs, self.prefs, path, True, ai_client)
        self.assertEqual(len(ai_client.calls), first_call_count + 3)

    def test_config_hash_change_triggers_reevaluation(self):
        ai_client = FakeAI([json.dumps(valid_ai_response("compatible"))] * 3)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ev.json"
            phase_evaluate(self.jobs, self.descs, self.prefs, path, False, ai_client)
            new_prefs = load_location_preferences(
                {"locations": ["Remote"], "regions": ["Europe"]})
            self.assertNotEqual(new_prefs["hash"], self.prefs["hash"])
            phase_evaluate(self.jobs, self.descs, new_prefs, path, False, ai_client)
            data = json.loads(path.read_text())
        self.assertTrue(all(r["config_hash"] == new_prefs["hash"]
                            for r in data["evaluations"]))

    def test_profile_hash_change_triggers_reevaluation(self):
        profile1 = {"languages": ["English"], "profile_description": "",
                    "hash": sha256_text("profile-1")}
        profile2 = {"languages": ["English", "German"],
                    "profile_description": "backend dev",
                    "hash": sha256_text("profile-2")}
        ai_client = FakeAI([json.dumps(valid_ai_response("compatible"))] * 3)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ev.json"
            phase_evaluate(self.jobs, self.descs, self.prefs, path, False,
                           ai_client, profile1)
            first_calls = len(ai_client.calls)
            # Same location prefs, different profile -> re-evaluation.
            ai_client.responses = [json.dumps(valid_ai_response("compatible"))] * 3
            phase_evaluate(self.jobs, self.descs, self.prefs, path, False,
                           ai_client, profile2)
            data = json.loads(path.read_text())
        self.assertEqual(len(ai_client.calls), first_calls + 3)
        self.assertTrue(all(r["profile_hash"] == profile2["hash"]
                            for r in data["evaluations"]))

    def test_profile_cached_on_second_run(self):
        profile = {"languages": ["English"], "profile_description": "dev",
                   "hash": sha256_text("profile-dev")}
        ai_client = FakeAI([json.dumps(valid_ai_response("compatible"))] * 3)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ev.json"
            phase_evaluate(self.jobs, self.descs, self.prefs, path, False,
                           ai_client, profile)
            first_calls = len(ai_client.calls)
            second = phase_evaluate(self.jobs, self.descs, self.prefs, path,
                                    False, ai_client, profile)
        self.assertEqual(len(ai_client.calls), first_calls)  # no new AI calls
        self.assertTrue(all(r.get("cache_hit") for r in second.values()))

    def test_jobs_without_description_go_to_review(self):
        ai_client = FakeAI([])
        jobs = [make_job("9"), make_job("10")]
        with tempfile.TemporaryDirectory() as tmp:
            results = phase_evaluate(jobs, {}, self.prefs,
                                     Path(tmp) / "ev.json", False, ai_client)
        self.assertEqual(len(ai_client.calls), 0)
        for rec in results.values():
            self.assertEqual(rec["status"], "no_description")


class TestRestrictionScenarios(unittest.TestCase):
    """Scenario tests: prompt content and end-to-end validation behavior for
    the restriction categories. The AI client is mocked; these verify the
    pipeline passes the right context and validates the structured output."""

    def setUp(self):
        self.prefs = load_location_preferences({
            "locations": ["Remote", "International", "Anywhere"],
            "regions": ["Europe", "Worldwide"],
        })

    def _evaluate(self, description, ai_response):
        job = make_job()
        ai_client = FakeAI([json.dumps(ai_response)])
        with tempfile.TemporaryDirectory() as tmp:
            results = phase_evaluate(
                [job],
                {job_key(job): {**job, "download_status": "success",
                                "description_text": description,
                                "content_hash": sha256_text(description)}},
                self.prefs, Path(tmp) / "ev.json", False, ai_client)
        return results[job_key(job)], ai_client

    def test_prompt_includes_preferences_and_metadata(self):
        desc = "Applicants must currently reside in the United States."
        rec, ai_client = self._evaluate(desc, valid_ai_response("incompatible",
                                                         "Applicants must currently reside in the United States.",
                                                         desc))
        system, user = ai_client.calls[0]
        self.assertIn("United States", user)  # description passed
        self.assertIn("Anywhere", user)  # configured location passed
        self.assertIn("Europe", user)  # configured region passed
        self.assertIn("Test Job", user)  # title passed
        self.assertIn("Acme", user)  # employer passed
        self.assertIn("location", system.lower())

    def test_residency_restriction(self):
        desc = "Remote position. Applicants must currently reside in the United States."
        rec, _ = self._evaluate(desc, valid_ai_response(
            "incompatible", "Applicants must currently reside in the United States.", desc))
        self.assertEqual(rec["decision"], "incompatible")
        self.assertIn("residency", rec["location"]["restriction_types"])

    def test_employment_country_restriction(self):
        desc = ("We can only employ candidates in countries where we have a "
                "registered entity: the United States and Canada only.")
        rec, _ = self._evaluate(desc, valid_ai_response(
            "incompatible",
            "We can only employ candidates in countries where we have a registered entity",
            desc, restriction_types=["employment_country"]))
        self.assertEqual(rec["decision"], "incompatible")
        self.assertIn("employment_country", rec["location"]["restriction_types"])

    def test_work_authorization_restriction(self):
        desc = ("Candidates must be legally authorized to work in Germany. "
                "Visa sponsorship is unavailable.")
        rec, _ = self._evaluate(desc, valid_ai_response(
            "incompatible",
            "Candidates must be legally authorized to work in Germany.", desc,
            restriction_types=["work_authorization"]))
        self.assertEqual(rec["decision"], "incompatible")
        self.assertIn("work_authorization", rec["location"]["restriction_types"])

    def test_remote_region_restriction(self):
        desc = "This remote role is available within Europe only."
        rec, _ = self._evaluate(desc, valid_ai_response(
            "incompatible", "This remote role is available within Europe only.", desc,
            restriction_types=["remote_work_region"]))
        self.assertEqual(rec["decision"], "incompatible")
        self.assertIn("remote_work_region", rec["location"]["restriction_types"])

    def test_timezone_only_requirement_not_rejected(self):
        desc = "You must overlap with US Eastern business hours (9am-5pm ET)."
        rec, _ = self._evaluate(desc, valid_ai_response("compatible"))
        self.assertEqual(rec["decision"], "compatible")
        self.assertFalse(rec["location"]["has_location_restriction"])

    def test_headquarters_mention_not_a_restriction(self):
        desc = ("Our headquarters are in New York. This position is fully remote "
                "and open worldwide.")
        rec, _ = self._evaluate(desc, valid_ai_response("compatible"))
        self.assertEqual(rec["decision"], "compatible")

    def test_team_location_mention_not_a_restriction(self):
        desc = "Work with our US-based engineering team from anywhere in the world."
        rec, _ = self._evaluate(desc, valid_ai_response("compatible"))
        self.assertEqual(rec["decision"], "compatible")

    def test_ambiguous_restriction_is_uncertain(self):
        desc = ("Please apply only if you can work from a location compatible with "
                "our hiring policy. Details available upon request.")
        rec, _ = self._evaluate(desc, valid_ai_response("uncertain"))
        self.assertEqual(rec["decision"], "uncertain")

    def test_empty_preferences_produce_uncertain(self):
        empty_prefs = load_location_preferences({"locations": [], "regions": []})
        job = make_job()
        desc = "Fully remote, worldwide."
        ai_client = FakeAI([json.dumps(valid_ai_response("uncertain"))])
        with tempfile.TemporaryDirectory() as tmp:
            results = phase_evaluate(
                [job],
                {job_key(job): {**job, "download_status": "success",
                                "description_text": desc,
                                "content_hash": sha256_text(desc)}},
                empty_prefs, Path(tmp) / "ev.json", False, ai_client)
        rec = results[job_key(job)]
        self.assertEqual(rec["decision"], "uncertain")
        self.assertIn("No location preferences", ai_client.calls[0][1])


class TestLanguageAndProfileScenarios(unittest.TestCase):
    """Scenario tests for the language + profile-fit checks: the prompt
    carries the configured knobs and the combined verdict is computed from
    the sub-decisions."""

    def setUp(self):
        self.prefs = load_location_preferences({
            "locations": ["Remote", "International", "Anywhere"],
            "regions": ["Europe", "Worldwide"],
        })
        self.profile = {
            "languages": ["English"],
            "profile_description": (
                "I am a JavaScript frontend, backend or full-stack developer. "
                "I am interested in hands-on development and consulting "
                "positions. I am not interested in sales, DevOps, marketing "
                "or management roles."
            ),
            "hash": sha256_text("profile"),
        }

    def _evaluate(self, description, ai_response):
        job = make_job()
        ai_client = FakeAI([json.dumps(ai_response)])
        with tempfile.TemporaryDirectory() as tmp:
            results = phase_evaluate(
                [job],
                {job_key(job): {**job, "download_status": "success",
                                "description_text": description,
                                "content_hash": sha256_text(description)}},
                self.prefs, Path(tmp) / "ev.json", False, ai_client,
                self.profile)
        return results[job_key(job)], ai_client

    def test_prompt_includes_languages_and_profile(self):
        desc = "Fully remote, worldwide."
        _, ai_client = self._evaluate(desc, valid_ai_response("compatible"))
        system, user = ai_client.calls[0]
        self.assertIn("English", user)
        self.assertIn("JavaScript frontend", user)
        self.assertIn("hands-on development", user)
        self.assertIn("not interested in sales", user)
        self.assertIn("language", system.lower())
        self.assertIn("profile", system.lower())

    def test_language_requirement_incompatible(self):
        desc = "Fluent German required for this position."
        resp = valid_ai_response("incompatible")
        resp["language"] = {
            **resp["language"],
            "decision": "incompatible",
            "required_languages": ["German"],
            "conflicting_languages": ["German"],
            "reasoning": "German required; candidate speaks only English.",
        }
        rec, _ = self._evaluate(desc, resp)
        self.assertEqual(rec["decision"], "incompatible")
        self.assertEqual(rec["language"]["decision"], "incompatible")
        self.assertIn("German", rec["language"]["conflicting_languages"])

    def test_english_requirement_compatible(self):
        desc = "All communication must be in English."
        rec, _ = self._evaluate(desc, valid_ai_response("compatible"))
        self.assertEqual(rec["decision"], "compatible")
        self.assertEqual(rec["language"]["decision"], "compatible")

    def test_profile_mismatch_incompatible(self):
        desc = "We are hiring a Sales Development Representative."
        resp = valid_ai_response("incompatible")
        resp["profile_fit"] = {
            **resp["profile_fit"],
            "decision": "incompatible",
            "conflicting_aspects": ["sales role"],
            "reasoning": "Sales role; candidate excludes sales.",
        }
        rec, _ = self._evaluate(desc, resp)
        self.assertEqual(rec["decision"], "incompatible")
        self.assertEqual(rec["profile_fit"]["decision"], "incompatible")

    def test_profile_match_compatible(self):
        desc = "JavaScript full-stack developer for consulting engagements."
        rec, _ = self._evaluate(desc, valid_ai_response("compatible"))
        self.assertEqual(rec["decision"], "compatible")
        self.assertEqual(rec["profile_fit"]["decision"], "compatible")

    def test_ambiguous_language_uncertain(self):
        desc = "Good communication skills in European languages."
        resp = valid_ai_response("uncertain")
        resp["language"] = {
            **resp["language"],
            "decision": "uncertain",
            "reasoning": "Ambiguous language expectation.",
        }
        rec, _ = self._evaluate(desc, resp)
        self.assertEqual(rec["decision"], "uncertain")
        self.assertEqual(rec["language"]["decision"], "uncertain")

    def test_location_compatible_but_language_incompatible(self):
        desc = "Remote worldwide. German C1 required."
        resp = valid_ai_response("incompatible")
        resp["location"] = {
            **resp["location"],
            "decision": "compatible",
            "has_location_restriction": False,
            "restriction_types": [],
            "restricted_locations": [],
        }
        resp["language"] = {
            **resp["language"],
            "decision": "incompatible",
            "conflicting_languages": ["German"],
        }
        rec, _ = self._evaluate(desc, resp)
        self.assertEqual(rec["decision"], "incompatible")
        self.assertEqual(rec["location"]["decision"], "compatible")


if __name__ == "__main__":
    unittest.main()