"""Regression guard: importing the pipeline must never mutate sys.path.

The refactor replaced every sys.path manipulation with a proper editable
install of the ``jobhunter`` package. This test pins that invariant: each
entry point is imported in a fresh subprocess and ``sys.path`` must be
identical before and after.
"""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Entry points exercised in fresh subprocesses. Each is either a module to
# import or a script to run with --list/--help (no pipeline work performed).
ENTRY_POINTS = [
    "jobhunter.runner",
    "jobhunter.root",
    "jobhunter.collectors",
    "jobhunter.common",
    "jobhunter.remotejobdaily",
    "jobhunter.evalpipeline.cli",
    "jobhunter.collectors.remotejobdaily",
    "jobhunter.collectors.jsgurujobs",
    "jobhunter.collectors.devbg",
    "jobhunter.collectors.jobgether",
    "scripts/update_jobs.py",
    "scripts/evaluate_job_locations.py",
]

# Script body: snapshot sys.path, import the target, compare.
SCRIPT = """
import json, runpy, sys
before = list(sys.path)
try:
    if {script}:
        runpy.run_path({target}, run_name="__not_main__")
    else:
        __import__({target})
    mutated = list(sys.path) != before
except SystemExit:
    mutated = list(sys.path) != before
print(json.dumps({{"mutated": mutated}}))
"""


def _env():
    # Strip PYTHONPATH so the editable install (not a path hack) provides
    # the jobhunter package; run from a neutral cwd so no cwd-relative path
    # can mask a regression.
    return {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}


class TestNoPathMutation(unittest.TestCase):
    """No entry point may touch sys.path on import."""

    def _run_import(self, code: str) -> dict:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, env=_env(), cwd=ROOT,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip())

    def test_module_imports_do_not_mutate_sys_path(self):
        for target in ENTRY_POINTS:
            if target.endswith(".py"):
                continue
            with self.subTest(target=target):
                code = SCRIPT.format(script=False, target=repr(target))
                result = self._run_import(code)
                self.assertFalse(
                    result["mutated"],
                    f"importing {target} mutated sys.path",
                )

    def test_script_imports_do_not_mutate_sys_path(self):
        for target in ENTRY_POINTS:
            if not target.endswith(".py"):
                continue
            with self.subTest(target=target):
                code = SCRIPT.format(
                    script=True, target=repr(str(ROOT / target))
                )
                result = self._run_import(code)
                self.assertFalse(
                    result["mutated"],
                    f"importing {target} mutated sys.path",
                )

    def test_entry_points_runnable_without_pythonpath(self):
        """update_jobs.py --list and evaluate_job_locations.py --help work."""
        for script, args in [
            ("update_jobs.py", ["--list"]),
            ("evaluate_job_locations.py", ["--help"]),
        ]:
            with self.subTest(script=script):
                proc = subprocess.run(
                    [sys.executable, str(ROOT / "scripts" / script), *args],
                    capture_output=True, text=True, env=_env(), cwd=ROOT,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
