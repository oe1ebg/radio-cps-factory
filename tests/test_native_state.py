import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / ".shared"))
import rcf  # noqa: E402


def done(stdout="", code=0, stderr=""):
    return {"exit_code": code, "timed_out": False, "stdout": stdout, "stderr": stderr}


def doc(revision, value):
    return done(json.dumps({"revision": revision, "value": value}))


TIMEOUT = {"exit_code": None, "timed_out": True, "stdout": "", "stderr": ""}


class NativeStateRetryTests(unittest.TestCase):
    def setUp(self):
        with patch.object(rcf, "archon_command", return_value=["archon"]):
            self.state = rcf.NativeState(Path("."), "run1")
        sleep = patch.object(rcf.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def put(self, puts, gets):
        """put(1, {"a": 1}) where each put raises a timeout or returns a code, and the reads answer in turn."""
        outcomes = iter(puts)

        def run(*args, **kwargs):
            outcome = next(outcomes)
            if outcome == "timeout":
                raise subprocess.TimeoutExpired("archon", 30)
            return subprocess.CompletedProcess(args, outcome, "", "refused")
        with patch.object(rcf.subprocess, "run", side_effect=run) as ran, \
                patch.object(rcf, "execute", side_effect=gets):
            try:
                self.state.put(1, {"a": 1})
            finally:
                self.puts = ran.call_count

    def test_a_read_that_times_out_is_tried_again(self):
        with patch.object(rcf, "execute", side_effect=[TIMEOUT, doc(4, {"a": 1})]):
            self.assertEqual(self.state.get(), (4, {"a": 1}))

    def test_a_read_that_keeps_timing_out_fails(self):
        with patch.object(rcf, "execute", side_effect=[TIMEOUT] * 3):
            with self.assertRaisesRegex(ValueError, "timed out"):
                self.state.get()

    def test_a_write_that_timed_out_before_it_landed_is_repeated(self):
        self.put(["timeout", 0], [doc(1, {})])
        self.assertEqual(self.puts, 2)

    def test_a_write_that_landed_before_the_timeout_is_not_repeated(self):
        self.put(["timeout"], [doc(2, {"a": 1})])
        self.assertEqual(self.puts, 1)

    def test_a_write_that_landed_with_other_content_fails(self):
        with self.assertRaisesRegex(ValueError, "changed"):
            self.put(["timeout"], [doc(2, {"a": 2})])

    def test_a_document_that_moved_on_fails(self):
        with self.assertRaisesRegex(ValueError, "changed"):
            self.put(["timeout"], [doc(3, {"a": 1})])

    def test_a_write_that_keeps_timing_out_fails(self):
        with self.assertRaisesRegex(ValueError, "timed out"):
            self.put(["timeout"] * 3, [doc(1, {})] * 3)
        self.assertEqual(self.puts, 3)

    def test_a_refused_write_is_not_repeated(self):
        with self.assertRaisesRegex(ValueError, "refused"):
            self.put([1], [])
        self.assertEqual(self.puts, 1)


if __name__ == "__main__":
    unittest.main()
