"""Tests for the thin CLI entry point scripts/evaluate_job_locations.py.

Mirrors the original test class TestCommandLine. The script file is loaded
directly (importlib) so parse_args stays reachable without running main().
"""
import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_SPEC = importlib.util.spec_from_file_location(
    "evaluate_job_locations", ROOT / "scripts" / "evaluate_job_locations.py"
)
elj = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(elj)


class TestCommandLine(unittest.TestCase):
    def test_defaults(self):
        args = elj.parse_args([])
        self.assertEqual(args.workers, 8)
        self.assertFalse(args.refresh)
        self.assertFalse(args.skip_download)
        self.assertFalse(args.reevaluate)
        self.assertTrue(args.input.endswith("shortlist.json"))

    def test_overrides(self):
        args = elj.parse_args(["--workers", "12", "--refresh", "--skip-download",
                               "--reevaluate", "--input", "/tmp/in.json",
                               "--output-dir", "/tmp/out"])
        self.assertEqual(args.workers, 12)
        self.assertTrue(args.refresh)
        self.assertTrue(args.skip_download)
        self.assertTrue(args.reevaluate)
        self.assertEqual(args.input, "/tmp/in.json")
        self.assertEqual(args.output_dir, "/tmp/out")


if __name__ == "__main__":
    unittest.main()