"""Tests for the stage-2 CLI (jobhunter.evalpipeline.cli).

JOB_HUNTER_ROOT must be set (parse_args resolves the default paths from it);
it points at the repo root in these tests.
"""
import os
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ["JOB_HUNTER_ROOT"] = str(ROOT)

from jobhunter.evalpipeline.cli import parse_args


class TestCommandLine(unittest.TestCase):
    def test_defaults(self):
        args = parse_args([])
        self.assertEqual(args.workers, 8)
        self.assertFalse(args.refresh)
        self.assertFalse(args.skip_download)
        self.assertFalse(args.reevaluate)
        self.assertFalse(args.no_html)
        self.assertTrue(args.db.endswith("jobs.sqlite3"))
        self.assertTrue(args.llm_config.endswith("llm.json"))
        self.assertIsNone(args.output_dir)  # default: repo root

    def test_overrides(self):
        args = parse_args(["--workers", "12", "--refresh", "--skip-download",
                           "--reevaluate", "--no-html", "--db", "/tmp/jobs.sqlite3",
                           "--output-dir", "/tmp/out",
                           "--llm-config", "/tmp/llm.json"])
        self.assertEqual(args.workers, 12)
        self.assertTrue(args.refresh)
        self.assertTrue(args.skip_download)
        self.assertTrue(args.reevaluate)
        self.assertTrue(args.no_html)
        self.assertEqual(args.db, "/tmp/jobs.sqlite3")
        self.assertEqual(args.output_dir, "/tmp/out")
        self.assertEqual(args.llm_config, "/tmp/llm.json")


if __name__ == "__main__":
    unittest.main()
