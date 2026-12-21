"""Tests for jobhunter.common.json_io: atomic write, load, hashing, timestamps."""
import json
import tempfile
import unittest
from pathlib import Path

from jobhunter.common.json_io import load_json, now_iso, sha256_text, write_json


class TestWriteJson(unittest.TestCase):
    def test_write_json_atomic(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            test_path = Path(tmpdir) / "test.json"
            payload = {"test": "data", "count": 42}
            write_json(test_path, payload)
            self.assertTrue(test_path.exists())
            loaded = json.loads(test_path.read_text(encoding="utf-8"))
            self.assertEqual(loaded, payload)

    def test_write_json_creates_directories(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            nested_path = Path(tmpdir) / "nested" / "dir" / "test.json"
            write_json(nested_path, {"nested": True})
            self.assertTrue(nested_path.exists())
            self.assertEqual(json.loads(nested_path.read_text()), {"nested": True})

    def test_write_json_no_temp_file_left(self):
        """The atomic temp file is renamed away; nothing is left behind."""
        with tempfile.TemporaryDirectory() as tmpdir:
            test_path = Path(tmpdir) / "test.json"
            write_json(test_path, {"a": 1})
            self.assertEqual(list(Path(tmpdir).iterdir()), [test_path])

    def test_write_json_replaces_existing_content(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            test_path = Path(tmpdir) / "test.json"
            write_json(test_path, {"old": True})
            write_json(test_path, {"new": True})
            self.assertEqual(json.loads(test_path.read_text()), {"new": True})

    def test_write_json_preserves_unicode_and_trailing_newline(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            test_path = Path(tmpdir) / "test.json"
            write_json(test_path, {"text": "caf\u00e9"})
            raw = test_path.read_text(encoding="utf-8")
            self.assertIn("caf\u00e9", raw)  # ensure_ascii=False
            self.assertTrue(raw.endswith("\n"))


class TestLoadJson(unittest.TestCase):
    def test_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "test.json"
            write_json(path, {"x": [1, 2, 3]})
            self.assertEqual(load_json(path), {"x": [1, 2, 3]})

    def test_missing_file_returns_none(self):
        self.assertIsNone(load_json(Path("/nonexistent/file.json")))

    def test_invalid_json_returns_none(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "bad.json"
            path.write_text("{ not json", encoding="utf-8")
            self.assertIsNone(load_json(path))


class TestHashingAndTimestamps(unittest.TestCase):
    def test_sha256_text(self):
        self.assertEqual(sha256_text("abc"),
                         "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
        self.assertNotEqual(sha256_text("a"), sha256_text("b"))

    def test_now_iso_is_utc_isoformat(self):
        from datetime import datetime
        value = now_iso()
        parsed = datetime.fromisoformat(value)
        self.assertIsNotNone(parsed.tzinfo)


if __name__ == "__main__":
    unittest.main()
