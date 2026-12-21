"""Entry-point ergonomics tests.

Covers the failure modes that must never regress:

- Missing/invalid JOB_HUNTER_ROOT must produce a clean one-line ERROR
  message and exit 1 — never a raw Python traceback.
- ``python3 -m jobhunter.runner`` / ``python3 -m jobhunter.evalpipeline.cli``
  must actually execute (they have ``__main__`` guards).
- The top-level wrapper scripts (run_update_jobs.sh,
  run_evaluate_job_locations.sh) must set JOB_HUNTER_ROOT themselves and
  work from any working directory.
"""
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _env(strip_root: bool = True, **extra: str) -> dict:
    """Environment without PYTHONPATH (editable install provides the package)."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    if strip_root:
        env.pop("JOB_HUNTER_ROOT", None)
    env.update(extra)
    return env


class TestMissingRootFailsCleanly(unittest.TestCase):
    """Unset/invalid JOB_HUNTER_ROOT -> exit 1, clean ERROR, no traceback."""

    def _assert_clean_error(self, proc: subprocess.CompletedProcess) -> None:
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("ERROR:", proc.stderr)
        self.assertIn("JOB_HUNTER_ROOT", proc.stderr)

    def test_evaluate_cli_without_root(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts/evaluate_job_locations.py")],
            capture_output=True, text=True, env=_env(), cwd="/tmp",
        )
        self._assert_clean_error(proc)

    def test_evaluate_cli_with_invalid_root(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts/evaluate_job_locations.py")],
            capture_output=True, text=True,
            env=_env(JOB_HUNTER_ROOT="/nonexistent/path"), cwd="/tmp",
        )
        self._assert_clean_error(proc)

    def test_update_jobs_collector_without_root(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts/update_jobs.py"),
             "--collector", "remotejobdaily"],
            capture_output=True, text=True, env=_env(), cwd="/tmp",
        )
        self._assert_clean_error(proc)

    def test_update_jobs_collector_with_invalid_root(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts/update_jobs.py"),
             "--collector", "remotejobdaily"],
            capture_output=True, text=True,
            env=_env(JOB_HUNTER_ROOT="/nonexistent/path"), cwd="/tmp",
        )
        self._assert_clean_error(proc)

    def test_evaluate_cli_help_works_without_root(self):
        """--help must not require the env var."""
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts/evaluate_job_locations.py"),
             "--help"],
            capture_output=True, text=True, env=_env(), cwd="/tmp",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("usage:", proc.stdout)

    def test_update_jobs_list_works_without_root(self):
        """--list must not require the env var."""
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts/update_jobs.py"), "--list"],
            capture_output=True, text=True, env=_env(), cwd="/tmp",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("remotejobdaily", proc.stdout)


class TestModuleEntryPointGuards(unittest.TestCase):
    """python3 -m jobhunter.<...> must execute, not import silently."""

    def test_m_runner_list(self):
        proc = subprocess.run(
            [sys.executable, "-m", "jobhunter.runner", "--list"],
            capture_output=True, text=True, env=_env(), cwd="/tmp",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("remotejobdaily", proc.stdout)

    def test_m_runner_no_args_runs_collectors(self):
        """Without root, -m jobhunter.runner fails cleanly (exit 1)."""
        proc = subprocess.run(
            [sys.executable, "-m", "jobhunter.runner"],
            capture_output=True, text=True, env=_env(), cwd="/tmp",
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("JOB_HUNTER_ROOT", proc.stderr)

    def test_m_cli_help(self):
        proc = subprocess.run(
            [sys.executable, "-m", "jobhunter.evalpipeline.cli", "--help"],
            capture_output=True, text=True, env=_env(), cwd="/tmp",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("usage:", proc.stdout)

    def test_m_cli_without_root(self):
        proc = subprocess.run(
            [sys.executable, "-m", "jobhunter.evalpipeline.cli"],
            capture_output=True, text=True, env=_env(), cwd="/tmp",
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("JOB_HUNTER_ROOT", proc.stderr)


class TestWrapperScripts(unittest.TestCase):
    """Top-level wrapper scripts set JOB_HUNTER_ROOT and forward args."""

    def test_run_update_jobs_list(self):
        proc = subprocess.run(
            [str(ROOT / "run_update_jobs.sh"), "--list"],
            capture_output=True, text=True, env=_env(), cwd="/tmp",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("remotejobdaily", proc.stdout)

    def test_run_evaluate_help(self):
        proc = subprocess.run(
            [str(ROOT / "run_evaluate_job_locations.sh"), "--help"],
            capture_output=True, text=True, env=_env(), cwd="/tmp",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("usage:", proc.stdout)

    def test_run_update_jobs_unknown_collector_exit_2(self):
        proc = subprocess.run(
            [str(ROOT / "run_update_jobs.sh"), "--collector", "no_such"],
            capture_output=True, text=True, env=_env(), cwd="/tmp",
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)

    def test_wrapper_sets_root_for_child(self):
        """The wrapper must export JOB_HUNTER_ROOT pointing at the repo."""
        proc = subprocess.run(
            [str(ROOT / "run_update_jobs.sh"), "--collector", "no_such"],
            capture_output=True, text=True,
            env=_env(strip_root=False, JOB_HUNTER_ROOT="/wrong/root"),
            cwd="/tmp",
        )
        # If the wrapper leaked /wrong/root, the error message would say so;
        # instead it must succeed at discovery (exit 2 = unknown collector).
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertNotIn("/wrong/root", proc.stderr)


if __name__ == "__main__":
    unittest.main()