"""Tests for jobhunter.evalpipeline.ai: prompt building, JSON extraction and
structured response validation.

Mirrors the original test class TestAIResponseValidation.
"""
import unittest

from jobhunter.evalpipeline import ai


class TestAIResponseValidation(unittest.TestCase):
    DESC = ("We are hiring. Applicants must currently reside in the United States. "
            "Remote within Europe only.")

    def base(self, **overrides):
        resp = {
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
        }
        resp.update(overrides)
        return resp

    def test_valid_response_passes(self):
        out = ai.validate_ai_response(self.base(), self.DESC)
        self.assertEqual(out["decision"], "incompatible")
        self.assertEqual(len(out["evidence"]), 1)

    def test_invalid_decision_rejected(self):
        with self.assertRaises(ValueError):
            ai.validate_ai_response(self.base(decision="maybe"), self.DESC)

    def test_unknown_restriction_type_rejected(self):
        with self.assertRaises(ValueError):
            ai.validate_ai_response(
                self.base(restriction_types=["vibes"]), self.DESC)

    def test_confidence_out_of_range_rejected(self):
        with self.assertRaises(ValueError):
            ai.validate_ai_response(self.base(confidence=1.5), self.DESC)
        with self.assertRaises(ValueError):
            ai.validate_ai_response(self.base(confidence=-0.1), self.DESC)

    def test_missing_fields_rejected(self):
        with self.assertRaises(ValueError):
            ai.validate_ai_response({"decision": "compatible"}, self.DESC)

    def test_fabricated_evidence_discarded(self):
        resp = self.base(evidence=[
            {"quote": "Candidates must live in Canada.", "interpretation": "x"}
        ])
        out = ai.validate_ai_response(resp, self.DESC)
        self.assertEqual(out["evidence"], [])

    def test_whitespace_varied_evidence_accepted(self):
        resp = self.base(evidence=[
            {"quote": "Applicants must currently reside in the  United States.",
             "interpretation": "x"}
        ])
        out = ai.validate_ai_response(resp, self.DESC)
        self.assertEqual(len(out["evidence"]), 1)

    def test_compatible_with_restriction_downgraded_to_uncertain(self):
        resp = self.base(decision="compatible")
        out = ai.validate_ai_response(resp, self.DESC)
        self.assertEqual(out["decision"], "uncertain")

    def test_extract_json_object_with_fences_and_prose(self):
        raw = 'Sure! Here is the result:\n```json\n{"decision": "compatible"}\n```\nDone.'
        obj = ai.extract_json_object(raw)
        self.assertEqual(obj["decision"], "compatible")

    def test_extract_json_object_no_json_raises(self):
        with self.assertRaises(ValueError):
            ai.extract_json_object("no json here")


if __name__ == "__main__":
    unittest.main()