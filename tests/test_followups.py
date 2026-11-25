"""Issues 80 and 83: a failed state write during path approval, a ready verdict without checks, a radio command that
cannot be killed, a short deny term named by its variable."""
import json
import os
import unittest
from unittest.mock import patch

import test_rcf as base

rcf, PY = base.rcf, base.PY


class PathApprovalWriteFails(base.RoundTests):
    def test_a_failed_state_write_keeps_the_approved_specification_valid(self):
        self.approved()
        self.validated_round(extra=["docs/new.md"])
        before = self.gates.approved()
        real = self.gates.state.put
        calls = []

        def failing(revision, value):
            calls.append(1)
            if len(calls) == 1:
                raise ValueError("State update failed: busy")
            real(revision, value)

        with patch.object(self.gates.state, "put", failing):
            with self.assertRaisesRegex(ValueError, "State update failed"):
                self.gates.round_start({"decision": {"decision": "approve"}})
        self.assertEqual(self.gates.approved(), before)  # no "Approved specification changed"
        start = self.gates.round_start({"decision": {"decision": "approve"}})  # the same answer works on the retry
        self.assertTrue(start["allowed"])
        self.assertIn("docs/new.md", self.gates.approved()["affected_paths"])


class ReadyNeedsChecks(base.RoundTests):
    def test_a_round_whose_checkpoint_ran_no_check_is_never_ready(self):
        self.approved()
        start = self.gates.round_start({})
        self.implement()
        point = self.gates.checkpoint({"report": {"status": "BLOCKED", "summary": "More files are needed.",
                                                  "needed_paths": ["src/cli.py"]}})
        self.assertEqual(point["qa"], False)
        saved = json.loads((self.gates.artifacts / "rounds/1/checkpoint.json").read_text())
        self.assertEqual(saved["checks"], [])
        self.gates.qa_prepare({})  # a reopened round: QA ran against the committed work
        self.gates.qa({"report": self.qa_report()})
        verdict = self.gates.verdict({"start": start})
        self.assertFalse(verdict["ready"], verdict)


class RadioKill(base.RadioTests):
    def test_a_radio_command_that_cannot_be_signalled_is_a_timed_out_check(self):
        holder = ("import subprocess, sys\n"
                  "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3)'], start_new_session=True)\n"
                  "import time; time.sleep(4)\n")
        with patch.object(rcf.os, "killpg", side_effect=PermissionError("not permitted")):
            run = rcf.run_radio_command([PY, "-c", holder], self.repo, 1, base.RADIO_PORT, ())
        self.assertTrue(run["timed_out"])
        self.assertIsNone(run["exit_code"])


class ShortTermNamesVariable(unittest.TestCase):
    def test_the_error_names_the_variable_and_the_count_never_the_term(self):
        with patch.dict(os.environ, {"TEST_DENY": "LongEnough|K5|Q7"}):
            with self.assertRaisesRegex(ValueError, "TEST_DENY has 2 terms that are too short") as caught:
                rcf.leakguard.deny_terms(["TEST_DENY"])
        self.assertNotIn("K5", str(caught.exception))
        self.assertNotIn("Q7", str(caught.exception))


def load_tests(loader, tests, pattern):
    """Run only the tests defined here, not the ones the base classes bring along."""
    suite = unittest.TestSuite()
    for cls in (PathApprovalWriteFails, ReadyNeedsChecks, RadioKill, ShortTermNamesVariable):
        for name in loader.getTestCaseNames(cls):
            if name in cls.__dict__:
                suite.addTest(cls(name))
    return suite


if __name__ == "__main__":
    unittest.main()
