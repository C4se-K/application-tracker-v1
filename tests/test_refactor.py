"""The package layout works: tracker/, scripts/, tests/, with config in the repo root."""

import importlib
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

MODULES = [
    "tracker.db",
    "tracker.login",
    "tracker.sync",
    "tracker.process",
    "tracker.main",
    "scripts.check_parse",
]


def run_from_root(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, *args], cwd=ROOT, capture_output=True, text=True, timeout=120
    )


class LayoutTest(unittest.TestCase):
    def test_all_modules_import(self):
        for name in MODULES:
            with self.subTest(module=name):
                importlib.import_module(name)

    def test_config_and_requirements_stay_in_root(self):
        from tracker import db

        self.assertEqual(db.PROJECT_ROOT, ROOT)
        self.assertEqual(db.CONFIG_PATH, ROOT / "config.json")
        self.assertTrue(db.CONFIG_PATH.is_file())
        self.assertTrue((ROOT / "requirements.txt").is_file())
        self.assertIn("db_path", db.load_config())

    def test_no_python_files_left_in_root(self):
        self.assertEqual(sorted(p.name for p in ROOT.glob("*.py")), [])

    def test_packages_have_init(self):
        for package in ("tracker", "scripts", "tests"):
            with self.subTest(package=package):
                self.assertTrue((ROOT / package / "__init__.py").is_file())

    def test_tracker_main_resolves_from_root(self):
        # Import only: the __main__ guard keeps the daemon loop from starting.
        result = run_from_root("-c", "import tracker.main as m; assert callable(m.main)")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_check_parse_script_runs_from_root(self):
        # --help exits in argparse, before any sign-in or network call.
        result = run_from_root("-m", "scripts.check_parse", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--count", result.stdout)


if __name__ == "__main__":
    unittest.main()
