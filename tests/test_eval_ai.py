"""Tests for jobhunter.evalpipeline.ai: prompt building, JSON extraction and
structured response validation (combined location + language + profile_fit
schema).
"""
import unittest

from jobhunter.evalpipeline import ai


class TestAIResponseValidation(unittest.TestCase):
    DESC = ("We are hiring. Applicants must currently reside in the United States. "
            "Remote within Europe only.")

    def base(self, **overrides):
        resp = {
            "decision": "incompatible",
            "location": {
                "decision": "incompatible",
                "has_location_restriction": True,
                "restriction_types": ["residency"],
                "restricted_locations": ["United States"],
                "allowed_locations": [],
                "reasoning": "US residency required.",
                "evidence": [{"quote": "Applicants must currently reside in the United States.",
                              "interpretation": "Explicit US residency requirement."}],
                "configuration_match": "config excludes US",
                "confidence": 0.95,
            },
            "language": {
                "decision": "compatible",
                "required_languages": [],
                "conflicting_languages": [],
                "reasoning": "English working language only.",
                "evidence": [],
                "configuration_match": "candidate speaks English",
                "confidence": 0.95,
            },
            "profile_fit": {
                "decision": "compatible",
                "matching_aspects": [],
                "conflicting_aspects": [],
                "reasoning": "Role matches profile.",
                "evidence": [],
                "configuration_match": "role matches profile",
                "confidence": 0.95,
            },
            "reasoning": "Location restriction present.",
            "confidence": 0.95,
        }
        # Apply overrides: top-level keys or "location"/"language"/"profile_fit"
        # sub-dicts (merged).
        for key, value in overrides.items():
            if key in ("location", "language", "profile_fit"):
                resp[key].update(value)
            else:
                resp[key] = value
        return resp

    def test_valid_response_passes(self):
        out = ai.validate_ai_response(self.base(), self.DESC)
        self.assertEqual(out["decision"], "incompatible")
        self.assertEqual(out["location"]["decision"], "incompatible")
        self.assertEqual(len(out["location"]["evidence"]), 1)
        self.assertEqual(out["language"]["decision"], "compatible")
        self.assertEqual(out["profile_fit"]["decision"], "compatible")

    def test_invalid_location_decision_rejected(self):
        with self.assertRaises(ValueError):
            ai.validate_ai_response(self.base(location={"decision": "maybe"}), self.DESC)

    def test_missing_language_subcheck_rejected(self):
        resp = self.base()
        del resp["language"]
        with self.assertRaises(ValueError):
            ai.validate_ai_response(resp, self.DESC)

    def test_missing_profile_fit_subcheck_rejected(self):
        resp = self.base()
        del resp["profile_fit"]
        with self.assertRaises(ValueError):
            ai.validate_ai_response(resp, self.DESC)

    def test_unknown_restriction_type_rejected(self):
        with self.assertRaises(ValueError):
            ai.validate_ai_response(
                self.base(location={"restriction_types": ["vibes"]}), self.DESC)

    def test_confidence_out_of_range_rejected(self):
        with self.assertRaises(ValueError):
            ai.validate_ai_response(self.base(location={"confidence": 1.5}), self.DESC)
        with self.assertRaises(ValueError):
            ai.validate_ai_response(self.base(confidence=-0.1), self.DESC)

    def test_missing_fields_rejected(self):
        with self.assertRaises(ValueError):
            ai.validate_ai_response({"decision": "compatible"}, self.DESC)

    def test_fabricated_evidence_discarded(self):
        resp = self.base(location={
            "evidence": [{"quote": "Candidates must live in Canada.", "interpretation": "x"}]
        })
        out = ai.validate_ai_response(resp, self.DESC)
        self.assertEqual(out["location"]["evidence"], [])

    def test_whitespace_varied_evidence_accepted(self):
        resp = self.base(location={
            "evidence": [{"quote": "Applicants must currently reside in the  United States.",
                          "interpretation": "x"}]
        })
        out = ai.validate_ai_response(resp, self.DESC)
        self.assertEqual(len(out["location"]["evidence"]), 1)

    def test_compatible_with_restriction_downgraded_to_uncertain(self):
        resp = self.base(location={"decision": "compatible",
                                   "has_location_restriction": True})
        out = ai.validate_ai_response(resp, self.DESC)
        self.assertEqual(out["decision"], "uncertain")
        self.assertEqual(out["location"]["decision"], "uncertain")

    def test_combined_decision_incompatible_wins(self):
        resp = self.base(language={"decision": "incompatible"},
                         profile_fit={"decision": "uncertain"})
        out = ai.validate_ai_response(resp, self.DESC)
        self.assertEqual(out["decision"], "incompatible")

    def test_combined_decision_uncertain_when_no_incompatible(self):
        resp = self.base(decision="uncertain",
                         location={"decision": "compatible"},
                         language={"decision": "uncertain"},
                         profile_fit={"decision": "compatible"})
        out = ai.validate_ai_response(resp, self.DESC)
        self.assertEqual(out["decision"], "uncertain")

    def test_combined_decision_compatible_when_all_compatible(self):
        resp = self.base(decision="compatible",
                         location={"decision": "compatible",
                                   "has_location_restriction": False},
                         language={"decision": "compatible"},
                         profile_fit={"decision": "compatible"})
        out = ai.validate_ai_response(resp, self.DESC)
        self.assertEqual(out["decision"], "compatible")

    def test_model_top_level_contradiction_overridden(self):
        # Model says compatible at top level but reports an incompatible
        # language check; the computed decision must win.
        resp = self.base(decision="compatible",
                         language={"decision": "incompatible"})
        out = ai.validate_ai_response(resp, self.DESC)
        self.assertEqual(out["decision"], "incompatible")

    def test_language_required_languages_validated(self):
        resp = self.base(language={"required_languages": "German"})
        with self.assertRaises(ValueError):
            ai.validate_ai_response(resp, self.DESC)

    def test_profile_conflicting_aspects_validated(self):
        resp = self.base(profile_fit={"conflicting_aspects": "sales"})
        with self.assertRaises(ValueError):
            ai.validate_ai_response(resp, self.DESC)

    def test_extract_json_object_with_fences_and_prose(self):
        raw = 'Sure! Here is the result:\n```json\n{"decision": "compatible"}\n```\nDone.'
        obj = ai.extract_json_object(raw)
        self.assertEqual(obj["decision"], "compatible")

    def test_extract_json_object_no_json_raises(self):
        with self.assertRaises(ValueError):
            ai.extract_json_object("no json here")


class TestPromptBuilding(unittest.TestCase):
    def test_prompt_includes_languages_and_profile(self):
        job = {"title": "T", "company": "C", "location": "Remote",
               "regions": [], "working_hour_regions": []}
        prefs = {"locations": ["Remote"], "regions": ["Worldwide"], "hash": "h"}
        profile = {"languages": ["English", "German"],
                   "profile_description": "JS full-stack developer",
                   "hash": "p"}
        prompt = ai.build_user_prompt(job, prefs, "desc", profile)
        self.assertIn("German", prompt)
        self.assertIn("JS full-stack developer", prompt)
        self.assertIn("desc", prompt)

    def test_prompt_without_profile_defaults(self):
        job = {"title": "T", "company": "C", "location": "Remote",
               "regions": [], "working_hour_regions": []}
        prefs = {"locations": [], "regions": [], "hash": "h"}
        prompt = ai.build_user_prompt(job, prefs, "desc")
        self.assertIn("English", prompt)  # default languages
        self.assertIn("No candidate profile description", prompt)


if __name__ == "__main__":
    unittest.main()
