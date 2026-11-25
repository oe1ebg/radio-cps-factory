"""Binding checks (issue #73): each test drives the gates into the state where exactly one check stops them."""
import json
import unittest

import test_rcf as base  # the module, not its classes: discovery would run every imported test class again

PY = base.PY


def own_tests_only(cls):
    """A subclass inherits the tests of its base. Keep only the ones the subclass defines."""
    for name in dir(cls):
        if name.startswith("test") and name not in cls.__dict__:
            setattr(cls, name, None)
    return cls


def rewrite(path, **changes):
    data = json.loads(path.read_text())
    data.update(changes)
    path.write_text(json.dumps(data))


@own_tests_only
class BindingTests(base.RoundTests):
    def ready_round(self):
        self.approved()
        _, _, verdict = self.round()
        self.assertTrue(verdict["ready"], verdict)

    def blocked_point(self, needed):
        return {"blocked": True, "report": {"status": "BLOCKED", "summary": "needs more files", "needed_paths": needed}}

    def test_approved_spec_digest_is_checked(self):
        self.approved()
        self.assertEqual(self.gates.approved()["title"], "Wider channels")
        rewrite(self.gates.artifacts / "approved-spec.json", summary="Changed after the approval.")
        with self.assertRaisesRegex(ValueError, "Approved specification changed or was never approved"):
            self.gates.approved()

    def test_specification_changed_after_its_check(self):
        self.start()
        check = self.spec()
        rewrite(self.gates.artifacts / "spec.json", summary="Changed after the check.")
        with self.assertRaisesRegex(ValueError, "Specification changed after its check"):
            self.gates.decide_spec(check, None)

    def test_qa_must_test_the_checkpoint_commit(self):
        self.approved()
        self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.qa_prepare({})
        self.git("commit", "-q", "--allow-empty", "-m", "moved after the checkpoint")
        with self.assertRaisesRegex(ValueError, "QA must test the checkpoint commit"):
            self.gates.qa({"report": self.qa_report()})

    def test_verdict_needs_qa_at_the_head_commit(self):
        self.approved()
        start = self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        rewrite(self.gates.artifacts / "rounds" / "1" / "qa.json", commit="0" * 40)  # QA passed at another commit
        verdict = self.gates.verdict({"start": start})
        self.assertFalse(verdict["ready"], verdict)

    def test_publish_needs_a_verdict_for_the_head_commit(self):
        self.ready_round()
        before = self.remote_refs()
        self.gates.state.value["verdict"]["commit"] = "0" * 40
        with self.assertRaisesRegex(ValueError, "No ready verdict for the current commit"):
            self.gates.publish({})
        self.assertEqual(self.remote_refs(), before)

    def test_result_needs_a_verdict_for_the_head_commit(self):
        self.ready_round()
        self.assertTrue(self.gates.result({})["ready"])
        self.gates.state.value["verdict"]["commit"] = "0" * 40
        self.assertFalse(self.gates.result({})["ready"])

    def test_publish_refuses_when_the_target_advanced(self):
        self.ready_round()
        self.advance_target()
        before = self.remote_refs()
        with self.assertRaisesRegex(ValueError, "The target advanced after the last round"):
            self.gates.publish({})
        self.assertEqual(self.remote_refs(), before)

    def test_qa_commands_may_not_run_inline_code(self):
        self.approved()
        self.gates.round_start({})
        self.implement()
        self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}})
        self.gates.qa_prepare({})
        for flag in ("-c", "-e"):
            with self.subTest(flag=flag):
                self.write(".factory-qa/t.py", "assert True\n")  # a valid QA file: only the flag is wrong
                result = self.gates.qa({"report": {"status": "PASS", "defects": [], "tests": [
                    {"id": "t", "argv": [PY, ".factory-qa/t.py", flag, "x"], "requirement_ids": ["REQ-1"]}]}})
                self.assertEqual(result["status"], "QA_DEFECT", result)
                self.assertIn("inline code", " ".join(result["problems"]))

    def test_publish_scans_commit_messages(self):
        self.git("commit", "-q", "--allow-empty", "-m", "chore: found with SecretVendorTool")  # before the run's base
        self.ready_round()
        with self.assertRaises(ValueError) as caught:
            self.gates.publish({})
        self.assertIn("leak filter", str(caught.exception))
        self.assertIn("commits", str(caught.exception))
        self.assertNotIn("SecretVendorTool", str(caught.exception))

    def test_path_request_shape_is_checked(self):
        self.approved()
        state = self.gates.state.get()[1]
        ask = self.gates.path_request(state, [], self.blocked_point(["docs/new.md"]), [])
        self.assertEqual(ask["paths"], ["docs/new.md"])  # the same request, well formed
        for bad in ("/etc/passwd", "docs\\new.md", "../escape.md", "docs/../../escape.md", "docs//new.md", "./new.md"):
            with self.subTest(path=bad):
                self.assertIsNone(self.gates.path_request(state, [], self.blocked_point([bad]), []))

    def test_path_request_never_asks_for_protected_paths(self):
        self.approved()
        state = self.gates.state.get()[1]
        for needed in (["src/gate.py"], ["conformance/oracle/new.json"], ["docs/new.md", "src/gate.py"]):
            with self.subTest(needed=needed):
                self.assertIsNone(self.gates.path_request(state, [], self.blocked_point(needed), []))


@own_tests_only
class RadioBindingTests(base.RadioTests):
    def test_radio_plan_refuses_a_candidate_that_is_not_the_tested_commit(self):
        self.approve_radio()
        verdict = self.validated_round()
        self.assertTrue(verdict["ready"], verdict)
        self.assertTrue(self.gates.radio_plan({})["ready"])
        rewrite(self.gates.artifacts / "rounds" / "1" / "qa.json", commit="0" * 40)
        plan = self.gates.radio_plan({})
        self.assertFalse(plan["ready"], plan)
        self.assertIn("not the tested commit", plan["reason"])


if __name__ == "__main__":
    unittest.main()
