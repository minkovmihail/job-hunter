"""
Tests for the generic collector runner (scripts/update_jobs.py) and the
collector module contract (scripts/collectors/__init__.py).

Covers:
- Discovery of the remotejobdaily collector
- The collector module contract (NAME + run() -> int)
- Running a single collector by name via the runner CLI
- Unknown-collector handling
- A fake collector in a temp directory (contract respected end to end)
"""
import io
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import update_jobs
from collectors import (
    CollectorError,
    discover_collectors,
    load_collector,
    run_collector,
    validate_collector_module,
)


class TestDiscovery(unittest.TestCase):
    """Collector discovery under scripts/collectors/."""

    def test_remotejobdaily_is_discovered(self):
        names = [info.name for info in discover_collectors()]
        self.assertIn("remotejobdaily", names)

    def test_discovered_entries_have_collector_module(self):
        for info in discover_collectors():
            self.assertTrue((info.path / "collector.py").is_file(),
                            f"missing collector.py in {info.path}")
            self.assertEqual(info.name, info.path.name)

    def test_load_remotejobdaily_honors_contract(self):
        module = load_collector("remotejobdaily")
        self.assertEqual(module.NAME, "remotejobdaily")
        self.assertTrue(callable(module.run))

    def test_load_unknown_collector_raises(self):
        with self.assertRaises(CollectorError):
            load_collector("does_not_exist")


class TestContractValidation(unittest.TestCase):
    """The module contract: NAME (str) + run() -> int."""

    def _module(self, **attrs):
        mod = types.ModuleType("fake")
        for k, v in attrs.items():
            setattr(mod, k, v)
        return mod

    def test_valid_module_passes(self):
        mod = self._module(NAME="fake", run=lambda: 0)
        validate_collector_module(mod, expected_name="fake")  # no raise

    def test_missing_name_rejected(self):
        mod = self._module(run=lambda: 0)
        with self.assertRaises(CollectorError):
            validate_collector_module(mod)

    def test_missing_run_rejected(self):
        mod = self._module(NAME="fake")
        with self.assertRaises(CollectorError):
            validate_collector_module(mod)

    def test_name_must_match_folder(self):
        mod = self._module(NAME="other", run=lambda: 0)
        with self.assertRaises(CollectorError):
            validate_collector_module(mod, expected_name="fake")

    def test_run_must_return_int(self):
        mod = self._module(NAME="fake", run=lambda: "not-an-int")
        with self.assertRaises(CollectorError):
            run_collector(mod)

    def test_run_collector_returns_code(self):
        mod = self._module(NAME="fake", run=lambda: 0)
        self.assertEqual(run_collector(mod), 0)

    def test_run_collector_failure_returns_1(self):
        def boom():
            raise RuntimeError("boom")
        mod = self._module(NAME="fake", run=boom)
        self.assertEqual(run_collector(mod), 1)


class TestRunnerCLI(unittest.TestCase):
    """update_jobs.py CLI behaviour."""

    def _run(self, argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = update_jobs.main(argv)
        return code, buf.getvalue()

    def test_list_shows_remotejobdaily(self):
        code, out = self._run(["--list"])
        self.assertEqual(code, 0)
        self.assertIn("remotejobdaily", out)

    def test_unknown_collector_exits_2(self):
        code, _ = self._run(["--collector", "no_such_collector"])
        self.assertEqual(code, 2)

    def test_single_collector_runs(self):
        calls = []

        def fake_run():
            calls.append(True)
            return 0

        module = types.ModuleType("fake_collector_module")
        module.NAME = "remotejobdaily"
        module.run = fake_run
        with patch.object(update_jobs, "load_collector", return_value=module):
            code, out = self._run(["--collector", "remotejobdaily"])
        self.assertEqual(code, 0)
        self.assertEqual(calls, [True])
        self.assertIn("remotejobdaily: OK", out)

    def test_failure_reported_in_summary(self):
        module = types.ModuleType("fake_collector_module")
        module.NAME = "remotejobdaily"
        module.run = lambda: 1
        with patch.object(update_jobs, "load_collector", return_value=module):
            code, out = self._run(["--collector", "remotejobdaily"])
        self.assertEqual(code, 1)
        self.assertIn("FAILED", out)

    def test_default_runs_all_discovered(self):
        ran = []

        def fake_load(name):
            mod = types.ModuleType(f"m_{name}")
            mod.NAME = name
            mod.run = lambda: ran.append(name) or 0
            return mod

        with patch.object(update_jobs, "load_collector", side_effect=fake_load):
            code, _ = self._run([])
        self.assertEqual(code, 0)
        self.assertIn("remotejobdaily", ran)


class TestFakeCollectorInTempDir(unittest.TestCase):
    """A fake collector placed in a temp collectors dir is discovered and run."""

    def test_temp_collector_discovered_and_run(self):
        import collectors as collectors_pkg

        with tempfile.TemporaryDirectory() as tmp:
            collectors_dir = Path(tmp) / "collectors"
            fake_dir = collectors_dir / "fakeboard"
            fake_dir.mkdir(parents=True)
            (fake_dir / "collector.py").write_text(
                "NAME = 'fakeboard'\n"
                "def run():\n"
                "    print('fake collector ran')\n"
                "    return 0\n",
                encoding="utf-8",
            )

            with patch.object(collectors_pkg, "COLLECTORS_DIR", collectors_dir), \
                 patch.object(update_jobs, "COLLECTORS_DIR", collectors_dir):
                infos = collectors_pkg.discover_collectors()
                self.assertEqual([i.name for i in infos], ["fakeboard"])

                module = collectors_pkg.load_collector("fakeboard")
                self.assertEqual(module.NAME, "fakeboard")
                self.assertTrue(callable(module.run))
                self.assertEqual(collectors_pkg.run_collector(module), 0)

                # And through the runner CLI.
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code = update_jobs.main([])
                out = buf.getvalue()
                self.assertEqual(code, 0)
                self.assertIn("fakeboard: OK", out)


if __name__ == "__main__":
    unittest.main()
