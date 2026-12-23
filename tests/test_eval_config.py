"""Tests for jobhunter.evalpipeline.config: configuration hash, AI config resolution.

Mirrors the original test classes TestConfigurationHash and
TestAIConfigResolution.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evalpipeline_support import ROOT

from jobhunter.evalpipeline import config


class TestConfigurationHash(unittest.TestCase):
    def test_prefs_from_config(self):
        cfg = {"locations": ["Remote", "Europe"], "regions": ["Worldwide"]}
        prefs = config.load_location_preferences(cfg)
        self.assertEqual(prefs["locations"], ["Remote", "Europe"])
        self.assertEqual(prefs["regions"], ["Worldwide"])
        self.assertTrue(prefs["hash"])

    def test_config_hash_changes_when_locations_change(self):
        c1 = {"locations": ["Remote"], "regions": ["Europe"]}
        c2 = {"locations": ["Remote"], "regions": ["Worldwide"]}
        p1 = config.load_location_preferences(c1)
        p2 = config.load_location_preferences(c2)
        self.assertNotEqual(p1["hash"], p2["hash"])

    def test_empty_prefs_explained_not_invented(self):
        prefs = config.load_location_preferences({"locations": [], "regions": []})
        explanation = config.preferences_explanation(prefs)
        self.assertIn("No location preferences", explanation)

    def test_explanation_uses_configured_values(self):
        prefs = config.load_location_preferences({"locations": ["Remote"], "regions": ["Europe"]})
        explanation = config.preferences_explanation(prefs)
        self.assertIn("Remote", explanation)
        self.assertIn("Europe", explanation)


class TestCandidateProfile(unittest.TestCase):
    """Language + profile-description knobs from config/llm.json."""

    def test_defaults_when_absent(self):
        profile = config.load_candidate_profile({})
        self.assertEqual(profile["languages"], ["English"])
        self.assertEqual(profile["profile_description"], "")
        self.assertTrue(profile["hash"])

    def test_values_from_config(self):
        profile = config.load_candidate_profile({
            "languages": ["English", "German"],
            "profile_description": "  JS full-stack developer  ",
        })
        self.assertEqual(profile["languages"], ["English", "German"])
        self.assertEqual(profile["profile_description"], "JS full-stack developer")

    def test_empty_languages_list_preserved(self):
        # An explicit empty list means "no languages configured" (uncertain).
        profile = config.load_candidate_profile({"languages": []})
        self.assertEqual(profile["languages"], [])

    def test_invalid_languages_type_raises(self):
        with self.assertRaises(config.AIConfigError):
            config.load_candidate_profile({"languages": "English"})

    def test_invalid_languages_content_raises(self):
        with self.assertRaises(config.AIConfigError):
            config.load_candidate_profile({"languages": ["", 5]})

    def test_invalid_profile_type_raises(self):
        with self.assertRaises(config.AIConfigError):
            config.load_candidate_profile({"profile_description": 5})

    def test_hash_changes_when_languages_or_profile_change(self):
        base = config.load_candidate_profile({"languages": ["English"]})
        diff_lang = config.load_candidate_profile({"languages": ["English", "German"]})
        diff_prof = config.load_candidate_profile(
            {"languages": ["English"], "profile_description": "backend dev"})
        self.assertNotEqual(base["hash"], diff_lang["hash"])
        self.assertNotEqual(base["hash"], diff_prof["hash"])

    def test_explanation_uses_configured_values(self):
        profile = config.load_candidate_profile({
            "languages": ["English", "Bulgarian"],
            "profile_description": "frontend developer",
        })
        explanation = config.profile_explanation(profile)
        self.assertIn("Bulgarian", explanation)
        self.assertIn("frontend developer", explanation)

    def test_empty_profile_explained_not_invented(self):
        profile = config.load_candidate_profile({"languages": []})
        explanation = config.profile_explanation(profile)
        self.assertIn("No languages are configured", explanation)
        self.assertIn("No candidate profile description", explanation)

    def test_resolve_ai_config_passes_knobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "config"
            cfg_dir.mkdir()
            (cfg_dir / "llm.json").write_text(json.dumps({
                "provider": "p", "model": "m", "base_url": "http://x/v1",
                "languages": ["English", "German"],
                "profile_description": "JS dev",
            }))
            cfg = config.resolve_ai_config(Path(tmp))
            self.assertEqual(cfg["languages"], ["English", "German"])
            self.assertEqual(cfg["profile_description"], "JS dev")
            profile = config.load_candidate_profile(cfg)
            self.assertEqual(profile["languages"], ["English", "German"])

    def test_resolve_ai_config_rejects_invalid_knobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "config"
            cfg_dir.mkdir()
            (cfg_dir / "llm.json").write_text(json.dumps({
                "provider": "p", "model": "m", "base_url": "http://x/v1",
                "languages": "English",
            }))
            with self.assertRaises(config.AIConfigError):
                config.resolve_ai_config(Path(tmp))

    def test_resolve_ai_config_custom_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            custom = Path(tmp) / "custom-llm.json"
            custom.write_text(json.dumps({
                "provider": "p", "model": "m", "base_url": "http://x/v1",
            }))
            cfg = config.resolve_ai_config(Path(tmp), custom)
            self.assertEqual(cfg["model"], "m")
            self.assertIsNone(cfg["languages"])  # not configured -> default later


class TestAIConfigResolution(unittest.TestCase):
    def test_reads_llm_json(self):
        cfg = config.resolve_ai_config(ROOT)
        self.assertEqual(cfg["model_ref"], "janas/qwen4-35b-a3b-gq4km")
        self.assertTrue(cfg["base_url"].startswith("http"))

    def test_missing_config_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(config.AIConfigError):
                config.resolve_ai_config(Path(tmp))

    def test_no_invented_key(self):
        cfg = config.resolve_ai_config(ROOT)
        # The local endpoint needs no key; nothing should be invented.
        self.assertIsNone(cfg["api_key"])

    def test_api_key_from_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "config"
            cfg_dir.mkdir()
            (cfg_dir / "llm.json").write_text(json.dumps({
                "provider": "test",
                "model": "some-model",
                "base_url": "http://127.0.0.1:9/v1",
                "api_key_env": "JOB_HUNTER_TEST_KEY",
            }))
            with patch.dict(os.environ, {"JOB_HUNTER_TEST_KEY": "secret"}):
                cfg = config.resolve_ai_config(Path(tmp))
            self.assertEqual(cfg["api_key"], "secret")

    def test_missing_required_field_raises(self):
        for payload in (
            {"model": "m", "base_url": "http://x/v1"},  # no provider
            {"provider": "p", "base_url": "http://x/v1"},  # no model
            {"provider": "p", "model": "m"},  # no base_url
        ):
            with tempfile.TemporaryDirectory() as tmp:
                cfg_dir = Path(tmp) / "config"
                cfg_dir.mkdir()
                (cfg_dir / "llm.json").write_text(json.dumps(payload))
                with self.assertRaises(config.AIConfigError):
                    config.resolve_ai_config(Path(tmp))

    def test_invalid_numeric_setting_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "config"
            cfg_dir.mkdir()
            (cfg_dir / "llm.json").write_text(json.dumps({
                "provider": "p", "model": "m",
                "base_url": "http://x/v1", "max_tokens": "many",
            }))
            with self.assertRaises(config.AIConfigError):
                config.resolve_ai_config(Path(tmp))

    def test_runtime_settings_default_when_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "config"
            cfg_dir.mkdir()
            (cfg_dir / "llm.json").write_text(json.dumps({
                "provider": "p", "model": "m", "base_url": "http://x/v1",
            }))
            cfg = config.resolve_ai_config(Path(tmp))
            self.assertEqual(cfg["max_tokens"], config.AI_MAX_TOKENS)
            self.assertEqual(cfg["temperature"], config.AI_TEMPERATURE)
            self.assertEqual(cfg["timeout_seconds"], float(config.AI_TIMEOUT))
            self.assertEqual(cfg["max_retries"], config.AI_MAX_RETRIES)


if __name__ == "__main__":
    unittest.main()