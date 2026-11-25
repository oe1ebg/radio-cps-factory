"""Issue 80: a stopped specification removes the seed copy, a refused radio plan is reported, a command that leaves a
process holding its output is a failed check and not a crash."""
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import test_rcf as base

rcf, PY = base.rcf, base.PY


class SeedStop(base.SeedTests):
    def stop(self, status):
        self.gates.state.value["spec_decision"] = {"for": "k", "result": {"status": status, "reason": "no"}}
        return self.gates.spec_result({})

    def test_a_stopped_or_rejected_specification_removes_the_seed_copy(self):
        for status in ("STOPPED", "REJECTED"):
            self.init()
            seed = self.gates.artifacts / "seed"
            self.assertTrue(seed.exists())
            self.assertEqual(self.stop(status)["status"], status)
            self.assertFalse(seed.exists(), status)
            self.assertTrue((self.gates.artifacts / "seed.json").exists())  # evidence stays

    def test_a_missing_decision_is_a_stop_and_removes_the_seed_copy(self):
        self.init()
        self.gates.state.value.pop("spec_decision", None)
        self.assertEqual(self.gates.spec_result({})["status"], "STOPPED")
        self.assertFalse((self.gates.artifacts / "seed").exists())

    def test_a_passed_specification_keeps_the_seed_copy_for_the_rounds(self):
        self.init()
        check = self.spec()
        self.assertEqual(self.gates.approve({"check": check})["status"], "PASS")
        self.gates.state.value["spec_decision"] = {"for": "k", "result": {"status": "PASS", "reason": ""}}
        self.assertEqual(self.gates.spec_result({})["status"], "PASS")
        self.assertTrue((self.gates.artifacts / "seed").exists())


class RadioRefusedReason(base.RadioTests):
    def test_a_refused_radio_plan_is_reported_by_result(self):
        self.approve_radio()
        self.validated_round()
        with patch.dict(os.environ, {"RCF_TEST_PORT": "not-a-device"}):
            plan = self.gates.radio_plan({})
        self.assertFalse(plan["ready"])
        detail = self.gates.result({})["detail"]
        self.assertIn("RCF_TEST_PORT is not set to a serial device", detail)
        self.assertNotIn("radio session comes next", detail)

    def test_the_record_ends_when_the_plan_is_ready(self):
        self.approve_radio()
        self.validated_round()
        with patch.dict(os.environ, {"RCF_TEST_PORT": "not-a-device"}):
            self.gates.radio_plan({})
        self.assertTrue(self.gates.radio_plan({})["ready"])
        self.assertIsNone(self.gates.state.value.get("radio_refused"))


class DetachedHolder(unittest.TestCase):
    HOLDER = ("import subprocess, sys\n"
              "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3)'], start_new_session=True)\n")

    def test_a_process_holding_the_output_is_a_timed_out_check_not_a_crash(self):
        with patch.object(rcf.os, "killpg", side_effect=PermissionError("not permitted")):
            result = rcf.execute([PY, "-c", self.HOLDER], Path.cwd(), timeout=1)
        self.assertTrue(result["timed_out"])
        self.assertIsNone(result["exit_code"])

    def test_a_vanished_group_is_a_timed_out_check_not_a_crash(self):
        with patch.object(rcf.os, "killpg", side_effect=ProcessLookupError()):
            result = rcf.execute([PY, "-c", self.HOLDER], Path.cwd(), timeout=1)
        self.assertTrue(result["timed_out"])
        self.assertIsNone(result["exit_code"])


def load_tests(loader, tests, pattern):
    """Run only the tests defined here, not the ones the base classes bring along."""
    suite = unittest.TestSuite()
    for cls in (SeedStop, RadioRefusedReason, DetachedHolder):
        for name in loader.getTestCaseNames(cls):
            if name in cls.__dict__:
                suite.addTest(cls(name))
    return suite


if __name__ == "__main__":
    unittest.main()
