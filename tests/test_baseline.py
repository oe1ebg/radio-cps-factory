"""The baseline gate: the project's checks run on the untouched base commit before any agent starts (issue #199)."""
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_rcf as T  # noqa: E402

rcf = T.rcf
FAILING_TEST = ("import unittest\n\n\nclass F(unittest.TestCase):\n    def test_fail(self):\n        self.fail('x')\n")


class BaselineCase(T.Repo):
    def setUp(self):
        super().setUp()
        self.store = T.MemoryState()
        self.gates.baselines = self.store

    def break_base(self):
        """A check that already fails at the base commit."""
        self.write("tests/test_base_fails.py", FAILING_TEST)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "broken base")

    def next_run(self, order="run2", **overrides):
        """Another run of the project at the current commit, with its own state and artifacts, sharing the store."""
        pol = rcf.validate_policy(T.policy(**overrides))
        gates = rcf.Gates(self.repo, self.root / ("artifacts-" + order), order, T.MemoryState(), self.store)
        gates.init({"preflight": {"ready": True, "policy": pol, "policy_digest": "d", "pack_digest": "p",
                                  "identity_public": gates.identity()}})
        return gates

    def counting(self, gates):
        ran = []
        original = gates.run

        def run(item, cwd=None):
            ran.append(item["id"])
            return original(item, cwd)
        return ran, patch.object(gates, "run", run)

    def passes(self):
        return self.store.value.get("passes", {})


class BaselineTests(BaselineCase):
    def test_a_passing_baseline_runs_every_check_and_stores_the_pass(self):
        self.start()
        ran, hook = self.counting(self.gates)
        with hook:
            result = self.gates.baseline({})
        self.assertEqual(ran, ["unit", "conformance"])  # the policy's checks and the oracle's: nothing else
        self.assertEqual((result["status"], result["failing"], result["reused_from"]), ("PASS", [], None))
        self.assertEqual(T.conforms("baseline", result), [])
        for name in ("unit", "conformance"):
            self.assertTrue((self.gates.artifacts / "baseline" / (name + ".log")).is_file())
        (key, entry), = self.passes().items()
        self.assertEqual((entry["run"], entry["commit"]), ("run1", self.git("rev-parse", "HEAD")))
        self.assertEqual(self.gates.state.value["baseline"]["status"], "PASS")

    def test_a_failing_baseline_fails_the_node_and_names_each_failing_check(self):
        self.break_base()
        self.start(oracle_checks=[{"id": "conformance", "argv": [T.PY, "-c", "raise SystemExit(3)"], "timeout_seconds": 60}])
        with self.assertRaises(ValueError) as caught:
            self.gates.baseline({})
        message = str(caught.exception)
        self.assertIn("Baseline failed", message)
        for name in ("unit", "conformance"):
            self.assertIn(name + " (log " + str(self.gates.artifacts / "baseline" / (name + ".log")) + ")", message)
        self.assertIn("baseline set to continue", message)
        self.assertNotIn("baseline", self.gates.state.value)
        self.assertEqual(self.passes(), {})  # a failure is never stored
        record = json.loads((self.gates.artifacts / "baseline" / "baseline.json").read_text())
        self.assertEqual([c["id"] for c in record["checks"] if c["exit_code"]], ["unit", "conformance"])

    def test_the_same_key_runs_nothing_and_records_the_earlier_run(self):
        self.start()
        self.gates.baseline({})
        later = self.next_run()
        ran, hook = self.counting(later)
        with hook:
            result = later.baseline({})
        self.assertEqual(ran, [])
        self.assertEqual((result["status"], result["reused_from"], result["ran"]), ("PASS", "run1", []))
        self.assertEqual(later.state.value["baseline"]["reused_from"], "run1")
        self.assertEqual(len(self.passes()), 1)

    def test_a_changed_commit_policy_or_fixture_digest_runs_the_checks_again(self):
        self.start()
        self.gates.baseline({})
        with self.subTest("policy"):
            gates = self.next_run("run2", checks=[{"id": "unit", "argv": [T.PY, "-m", "unittest", "discover", "-s", "tests"],
                                                    "timeout_seconds": 121}])
            ran, hook = self.counting(gates)
            with hook:
                self.assertIsNone(gates.baseline({})["reused_from"])
            self.assertEqual(ran, ["unit", "conformance"])
        with self.subTest("fixture digest"):
            gates = self.next_run("run3")
            ran, hook = self.counting(gates)
            with hook, patch.object(gates, "fixture_digest", return_value={"conformance/oracle/manifest.json": "0"}):
                self.assertIsNone(gates.baseline({})["reused_from"])
            self.assertEqual(ran, ["unit", "conformance"])
        with self.subTest("commit"):
            self.git("commit", "-q", "--allow-empty", "-m", "next")
            gates = self.next_run("run4")
            ran, hook = self.counting(gates)
            with hook:
                self.assertIsNone(gates.baseline({})["reused_from"])
            self.assertEqual(ran, ["unit", "conformance"])
        with self.subTest("unchanged"):
            gates = self.next_run("run5")
            self.assertEqual(gates.baseline({})["reused_from"], "run4")

    def test_a_failure_is_never_reused(self):
        self.break_base()
        self.start()
        with self.assertRaises(ValueError):
            self.gates.baseline({})
        later = self.next_run()
        ran, hook = self.counting(later)
        with hook, self.assertRaises(ValueError):
            later.baseline({})
        self.assertEqual(ran, ["unit", "conformance"])
        self.assertEqual(self.passes(), {})

    def test_continue_passes_the_node_records_the_failing_ids_and_names_them_in_every_brief(self):
        self.break_base()
        self.start()
        result = self.gates.baseline({"baseline": "continue"})
        self.assertEqual((result["status"], result["failing"]), ("CONTINUE", ["unit"]))
        self.assertEqual(T.conforms("baseline", result), [])
        self.assertEqual(self.gates.state.value["baseline"]["failing"], ["unit"])
        self.assertEqual(self.passes(), {})  # continuing stores nothing either
        check = self.spec()
        self.assertEqual(self.gates.approve({"check": check})["status"], "PASS")
        brief = json.loads(self.gates.round_start({})["brief"])
        self.assertEqual(brief["baseline_failing"], ["unit"])

    def test_a_passing_baseline_leaves_no_baseline_failing_in_the_brief(self):
        self.approved()
        self.gates.baseline({})
        self.assertNotIn("baseline_failing", json.loads(self.gates.round_start({})["brief"]))

    def named(self, *ids):
        """What the request gate records for an issue with a `Baseline failing:` line."""
        self.gates.update(intake={"issue": 7, "baseline_allowed": list(ids)})

    def test_a_named_failing_check_goes_on_is_recorded_and_is_never_stored(self):
        self.break_base()
        self.start()
        self.named("unit")
        result = self.gates.baseline({})
        self.assertEqual((result["status"], result["failing"], result["allowed_failing"]), ("ALLOWED", ["unit"], ["unit"]))
        self.assertEqual(T.conforms("baseline", result), [])
        self.assertEqual(self.gates.state.value["baseline"]["allowed_failing"], ["unit"])
        self.assertEqual(self.passes(), {})
        ran, hook = self.counting(self.gates)
        with hook:
            self.assertEqual(self.gates.baseline({}), result)  # a resumed node
        self.assertEqual(ran, [])

    def test_a_failing_check_outside_the_names_stops_the_run(self):
        self.break_base()
        self.start(oracle_checks=[{"id": "conformance", "argv": [T.PY, "-c", "raise SystemExit(3)"], "timeout_seconds": 60}])
        self.named("unit")
        with self.assertRaises(ValueError) as caught:
            self.gates.baseline({})
        self.assertIn("conformance (log ", str(caught.exception))
        self.assertNotIn("unit (log ", str(caught.exception))
        self.assertNotIn("baseline", self.gates.state.value)

    def test_a_named_check_that_could_not_run_stops_the_run(self):
        self.start()
        self.named("conformance")
        refused = lambda check: rcf.oracle_refusal(check, "The oracle is not available on this machine")
        with patch.object(self.gates, "run_oracle_check", refused), self.assertRaisesRegex(ValueError, "conformance \\(log "):
            self.gates.baseline({})
        self.assertNotIn("baseline", self.gates.state.value)

    def test_a_named_check_that_times_out_goes_on(self):
        self.start()
        self.named("conformance")
        hung = lambda check: {**rcf.oracle_refusal(check, ""), "timed_out": True}
        with patch.object(self.gates, "run_oracle_check", hung):
            result = self.gates.baseline({})
        self.assertEqual((result["status"], result["allowed_failing"]), ("ALLOWED", ["conformance"]))

    def test_a_named_check_that_passes_is_no_exception(self):
        self.start()
        self.named("unit")
        result = self.gates.baseline({})
        self.assertEqual((result["status"], result["allowed_failing"]), ("PASS", []))
        check = self.spec()
        self.assertFalse(check["approval_required"])
        self.assertNotIn("baseline_failing_allowed", self.gates.read("spec.json"))

    def test_a_specification_with_named_failing_checks_always_asks_the_owner(self):
        self.break_base()
        self.start()
        self.named("unit")
        self.gates.baseline({})
        check = self.spec()
        self.assertEqual((check["status"], check["approval_required"], check["owner"]), ("READY", True, True))
        self.assertEqual(self.gates.read("spec.json")["baseline_failing_allowed"], ["unit"])
        self.assertEqual(self.gates.approve({"decision": json.dumps({"decision": "approve"})})["status"], "PASS")
        self.assertEqual(self.gates.approved()["baseline_failing_allowed"], ["unit"])

    def test_the_owner_can_reject_the_named_checks(self):
        self.break_base()
        self.start()
        self.named("unit")
        self.gates.baseline({})
        self.spec()
        self.assertEqual(self.gates.approve({"decision": json.dumps({"decision": "reject"})})["status"], "REJECTED")

    def test_the_input_accepts_only_empty_or_continue(self):
        self.start()
        for bad in ("yes", "Continue ", "skip", 1, True, ["continue"]):
            with self.subTest(bad), self.assertRaises(ValueError) as caught:
                self.gates.baseline({"baseline": bad})
            self.assertIn("baseline must be empty or continue", str(caught.exception))
        self.assertNotIn("baseline", self.gates.state.value)
        self.assertEqual(self.gates.baseline({"baseline": ""})["status"], "PASS")
        self.assertEqual(self.gates.baseline({"baseline": "continue"})["status"], "PASS")  # a resumed node: same result

    def test_what_a_check_leaves_is_undone_and_recorded_and_ignored_files_stay(self):
        script = ("import pathlib\npathlib.Path('src/channels.py').write_text('changed\\n')\n"
                  "pathlib.Path('report.txt').write_text('x')\npathlib.Path('__pycache__').mkdir(exist_ok=True)\n"
                  "pathlib.Path('__pycache__/cache.bin').write_text('x')\n")
        self.start(checks=[{"id": "unit", "argv": [T.PY, "-c", script], "timeout_seconds": 60}])
        self.gates.baseline({})
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertFalse((self.repo / "report.txt").exists())
        self.assertEqual((self.repo / "src" / "channels.py").read_text(), "def width():\n    return 4\n")
        self.assertTrue((self.repo / "__pycache__" / "cache.bin").exists())
        record = json.loads((self.gates.artifacts / "baseline" / "baseline.json").read_text())
        self.assertEqual(sorted(record["cleaned"]), ["report.txt", "src/channels.py"])

    def test_a_failing_check_is_cleaned_up_too(self):
        script = "import pathlib\npathlib.Path('report.txt').write_text('x')\nraise SystemExit(1)\n"
        self.start(checks=[{"id": "unit", "argv": [T.PY, "-c", script], "timeout_seconds": 60}])
        with self.assertRaises(ValueError):
            self.gates.baseline({})
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_a_store_that_cannot_be_read_or_written_never_fails_a_passing_baseline(self):
        class Broken:
            def get(self):
                raise ValueError("State read failed")

            def put(self, revision, value):
                raise ValueError("State update failed")
        self.gates.baselines = Broken()
        self.start()
        self.assertEqual(self.gates.baseline({})["status"], "PASS")

    def test_the_store_keeps_the_newest_passes_only(self):
        self.start()
        with patch.object(rcf, "BASELINE_KEPT", 2):
            for number in range(3):
                self.gates.baseline_remember("key" + str(number), "c", [])
        self.assertEqual(list(self.passes()), ["key1", "key2"])


class RepairTests(T.Repo):
    """A run that starts on a named failing check is ready only when the check passes at the candidate."""
    implement = T.RoundTests.implement
    qa_report = T.RoundTests.qa_report
    round = T.RoundTests.round

    def setUp(self):
        super().setUp()
        self.gates.baselines = T.MemoryState()
        # Another size than the repair writes: Python would reuse the baseline's bytecode for a same-size rewrite
        # within one second.
        self.write("src/channels.py", "def width():\n    return 4  # broken\n")
        self.write("tests/test_base_width.py", "import unittest\nfrom src.channels import width\n\n\n"
                   "class W(unittest.TestCase):\n    def test_width(self):\n        self.assertEqual(width(), 8)\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "broken base")
        self.start()
        self.gates.update(intake={"issue": 7, "baseline_allowed": ["unit"]})

    def approve_after_baseline(self, data):
        self.assertEqual(self.gates.baseline(data)["allowed_failing"], ["unit"])
        self.spec()
        self.assertEqual(self.gates.approve({"decision": json.dumps({"decision": "approve"})})["status"], "PASS")

    def test_a_named_check_that_still_fails_is_not_ready(self):
        self.approve_after_baseline({})
        _, _, verdict = self.round(width=123, expected=123)
        self.assertFalse(verdict["ready"])

    def test_a_repaired_check_is_ready_and_the_pr_body_names_it(self):
        refused = lambda check: rcf.oracle_refusal(check, "The oracle is not available on this machine")
        with patch.object(self.gates, "run_oracle_check", refused):
            self.approve_after_baseline({"baseline": "continue"})
        _, _, verdict = self.round(width=8)
        self.assertTrue(verdict["ready"], verdict)
        body = self.gates.pr_body(self.gates.approved(), self.gates.state.value["verdict"], "main")  # as publish
        line, = [x for x in body.splitlines() if x.startswith("**Repaired baseline checks:**")]
        self.assertIn("`unit`", line)
        self.assertNotIn("`conformance`", line)  # it gave no result at the base commit, so nothing was repaired
        self.assertIn(self.gates.context()["base_sha"][:12], line)


class FixedOnTargetTests(BaselineCase):
    """An adopted run whose check fails on its branch only because the target has fixed the fault since."""
    TEST = ("import unittest\n\n\nclass D(unittest.TestCase):\n    def test_dep(self):\n"
            "        self.assertEqual(open('dep.txt').read(), '2\\n')\n")

    def adopted(self, target_fixes=True, branch_edits_dep=False, **policy):
        self.write("dep.txt", "1\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "dep")
        self.start(**policy)
        self.git("branch", "-f", "main", "HEAD")
        self.git("switch", "-q", "-c", "archon/adopted")
        self.write("tests/test_dep.py", self.TEST)
        if branch_edits_dep:
            self.write("dep.txt", "3\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "the PR")
        self.git("switch", "-q", "main")
        if target_fixes:
            self.write("dep.txt", "2\n")
            self.git("commit", "-q", "-am", "fix dep")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "archon/adopted")
        adopted = {**self.gates.context(), "stack_parent": {"status": "CONTINUES"}}
        patch.object(self.gates, "context", lambda: adopted).start()
        self.addCleanup(patch.stopall)
        return self.git("rev-parse", "HEAD")

    def assert_restored(self, head):
        self.assertEqual((self.git("rev-parse", "HEAD"), self.git("branch", "--show-current"), self.git("status", "--porcelain")),
                         (head, "archon/adopted", ""))

    def test_a_check_the_target_fixed_is_no_baseline_failure(self):
        for conflict in (False, True):
            with self.subTest(conflict=conflict):
                self.tearDown()
                self.setUp()
                head = self.adopted(branch_edits_dep=conflict)
                result = self.gates.baseline({})
                target = self.git("rev-parse", "origin/main")
                self.assertEqual((result["status"], result["failing"], result["fixed_on_target"]),
                                 ("PASS", [], [{"id": "unit", "commit": head, "target": target}]))
                self.assertEqual(T.conforms("baseline", result), [])
                self.assert_restored(head)
                record = json.loads((self.gates.artifacts / "baseline" / "baseline.json").read_text())
                self.assertEqual(record["fixed_on_target"], result["fixed_on_target"])
                self.assertEqual(self.passes(), {})  # the head itself failed: no pass is stored

    def test_a_check_that_fails_on_the_target_too_stops_the_run(self):
        head = self.adopted(target_fixes=False)
        with self.assertRaisesRegex(ValueError, "Baseline failed: these checks fail or cannot run on the base commit, "
                                                "before any change: unit \\(log "):
            self.gates.baseline({})
        self.assert_restored(head)
        self.assertNotIn("baseline", self.gates.state.value)

    def test_a_check_still_failing_stops_the_run_naming_only_it(self):
        head = self.adopted(oracle_checks=[{"id": "conformance", "argv": [T.PY, "-c", "raise SystemExit(3)"],
                                            "timeout_seconds": 60}])
        with self.assertRaises(ValueError) as caught:
            self.gates.baseline({})
        self.assertIn("conformance (log ", str(caught.exception))
        self.assertNotIn("unit (log", str(caught.exception))
        self.assert_restored(head)
        record = json.loads((self.gates.artifacts / "baseline" / "baseline.json").read_text())
        self.assertEqual([f["id"] for f in record["fixed_on_target"]], ["unit"])

    def test_a_check_that_rewrites_a_file_the_merge_staged_leaves_the_checkout_clean(self):
        head = self.adopted()
        original, calls = self.gates.run, []

        def run(item, cwd=None):
            calls.append(item["id"])
            if len(calls) > 2:  # the checks on the target, after the two at the branch head
                self.write("dep.txt", "rewritten\n")
                raise RuntimeError("boom")
            return original(item, cwd)
        with patch.object(self.gates, "run", run), self.assertRaisesRegex(RuntimeError, "boom"):
            self.gates.baseline({})
        self.assert_restored(head)

    def test_a_fresh_run_does_not_run_the_checks_again(self):
        self.adopted()
        patch.stopall()
        ran, hook = self.counting(self.gates)
        with hook, self.assertRaises(ValueError):
            self.gates.baseline({})
        self.assertEqual(ran, ["unit", "conformance"])

    def test_the_checkout_is_restored_when_a_check_raises(self):
        head = self.adopted()
        original, calls = self.gates.run, []

        def run(item, cwd=None):
            calls.append(item["id"])
            if len(calls) > 2:
                self.write("junk.txt", "x")
                raise RuntimeError("boom")
            return original(item, cwd)
        with patch.object(self.gates, "run", run), self.assertRaisesRegex(RuntimeError, "boom"):
            self.gates.baseline({})
        self.assert_restored(head)


if __name__ == "__main__":
    unittest.main()
