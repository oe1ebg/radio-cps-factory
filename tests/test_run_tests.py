"""tools/run_tests.py: the parallel test runner tools/ci.sh uses."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RUNNER = Path(__file__).resolve().parent.parent / "tools" / "run_tests.py"


def run(files: dict[str, str], jobs: int = 2) -> subprocess.CompletedProcess:
    with tempfile.TemporaryDirectory() as folder:
        for name, text in files.items():
            Path(folder, name).write_text(text, encoding="utf-8")
        return subprocess.run([sys.executable, str(RUNNER), "-j", str(jobs), "--dir", folder],
                              capture_output=True, text=True, encoding="utf-8", timeout=120)


PASSING = "import unittest\nclass T(unittest.TestCase):\n" + "".join(
    "    def test_" + str(k) + "(self):\n        pass\n" for k in range(5))


class RunTests(unittest.TestCase):
    def test_all_tests_pass(self):
        got = run({"test_a.py": PASSING, "test_b.py": PASSING}, jobs=3)
        self.assertEqual(got.returncode, 0, got.stdout)
        self.assertIn("Ran 10 tests in 3 workers", got.stdout)
        self.assertIn("OK", got.stdout)

    def test_a_failing_test_fails_the_run(self):
        failing = "import unittest\nclass T(unittest.TestCase):\n    def test_bad(self):\n        self.fail('boom')\n"
        got = run({"test_a.py": PASSING, "test_b.py": failing})
        self.assertEqual(got.returncode, 1)
        self.assertIn("FAILED", got.stdout)
        self.assertIn("boom", got.stdout)

    def test_a_module_that_does_not_import_fails_the_run(self):
        got = run({"test_a.py": PASSING, "test_b.py": "import no_such_module_here\n"})
        self.assertEqual(got.returncode, 1)
        self.assertIn("no_such_module_here", got.stdout)

    def test_no_tests_fails_the_run(self):
        got = run({"helper.py": "x = 1\n"})
        self.assertEqual(got.returncode, 1)
        self.assertIn("no tests found", got.stdout)

    def test_more_workers_than_tests(self):
        got = run({"test_a.py": PASSING}, jobs=50)
        self.assertEqual(got.returncode, 0, got.stdout)
        self.assertIn("Ran 5 tests in 5 workers", got.stdout)


if __name__ == "__main__":
    unittest.main()
