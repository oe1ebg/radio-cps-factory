"""The scope check in a round that merges the target, the base of a round that starts again, and restores that
never write through a symbolic link."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_rcf as T  # noqa: E402

rcf = T.rcf
DONE = {"report": {"status": "DONE", "summary": "s"}}


class Rounds(T.Repo):
    implement = T.RoundTests.implement
    qa_report = T.RoundTests.qa_report
    round = T.RoundTests.round
    advance_target = T.RoundTests.advance_target
    remote_refs = T.RoundTests.remote_refs
    safety_order = T.RoundTests.safety_order
    validated_then_target_moves = T.RoundTests.validated_then_target_moves

    def state(self):
        return self.gates.state.get()[1]

    def validate(self, start):
        """Checkpoint, QA and verdict of the open round. Returns the gate's answer and the saved verdict."""
        point = self.gates.checkpoint(DONE)
        self.assertTrue(point["qa"], point)
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        verdict = self.gates.verdict({"start": start})
        saved = json.loads((self.gates.artifacts / "rounds" / str(start["round"]) / "verdict.json").read_text())
        return verdict, saved

    def merge_round(self, *clean):
        """Round 1 needs a repair. Then the target changes src/channels.py (a conflict) and the given files (clean).
        Round 2 opens with the merge open; the implementer resolves the conflict. Round 1 writes a file of another
        size than round 2, so Python never takes round 1's cached bytecode for it."""
        self.git("push", "-q", "origin", "HEAD:main")
        self.assertFalse(self.round(width=17)[2]["stop"])
        self.advance_target("src/channels.py", "def width():\n    return 6\n")
        for name, text in clean:
            self.advance_target(name, text)
        start = self.gates.round_start({})
        self.assertEqual(json.loads(start["brief"])["conflicts"], ["src/channels.py"])
        self.implement(8)
        return start


class MergeRoundScopeTests(Rounds):
    """Issue #71: the checkpoint commits the implementer's work of a merge round inside the merge commit."""

    def test_a_merge_round_does_not_hide_files_outside_the_scope_or_on_safety_paths(self):
        self.approved()  # affected_paths: src/channels.py; an order without safety paths
        start = self.merge_round()
        self.write("src/write/backup.py", "def backup():\n    return 'sonnet'\n")  # a safety path
        self.write("docs/unapproved.md", "out of scope\n")
        verdict, saved = self.validate(start)
        self.assertEqual(len(self.git("log", "-1", "--format=%P").split()), 2)  # the work is in the merge commit
        self.assertEqual(saved["outside_scope"], ["docs/unapproved.md", "src/write/backup.py"])
        # A safety path of an order without safety paths: the owner is not asked, the run stops.
        self.assertEqual((verdict["ready"], verdict["stop"], verdict["ask"]), (False, True, False))
        self.assertIn("outside the approved affected_paths", verdict["reason"])
        self.assertEqual(self.state()["stage"], "ESCALATED")
        before = self.remote_refs()
        with self.assertRaisesRegex(ValueError, "No ready verdict"):
            self.gates.publish({})
        self.assertEqual(self.remote_refs(), before)

    def test_a_file_outside_the_scope_in_a_merge_round_asks_the_owner(self):
        self.approved()
        start = self.merge_round()
        self.write("docs/unapproved.md", "out of scope\n")
        verdict, saved = self.validate(start)
        self.assertEqual(saved["outside_scope"], ["docs/unapproved.md"])
        self.assertEqual((verdict["ready"], verdict["stop"], verdict["ask"]), (False, False, True))
        with self.assertRaisesRegex(ValueError, "No ready verdict"):
            self.gates.publish({})

    def test_a_file_the_implementer_deletes_in_a_merge_round_is_outside_the_scope(self):
        self.approved()
        start = self.merge_round(("docs/notes.md", "note\n"))
        (self.repo / "docs/notes.md").unlink()  # the target added it; the candidate drops it
        (self.repo / "SPEC.md").unlink()
        _, saved = self.validate(start)
        self.assertEqual(saved["outside_scope"], ["SPEC.md", "docs/notes.md"])

    def test_the_targets_own_files_do_not_count_in_a_merge_round(self):
        self.approved()
        start = self.merge_round(("docs/notes.md", "note\n"), ("src/gate.py", "ALLOWED = ['target']\n"),
                                 ("src/write/backup.py", "def backup():\n    return 'target'\n"))
        verdict, saved = self.validate(start)
        self.assertEqual(saved["outside_scope"], [])
        self.assertTrue(verdict["ready"], verdict)
        self.assertEqual(self.gates.publish({})["status"], "PUSHED")

    def test_a_file_that_the_base_and_the_target_both_changed_does_not_count(self):
        """A carried branch or a stacked parent changed a file before the run started, and the target changes another
        part of it. git merges both cleanly: the file differs from both parents, and the run did not touch it."""
        lines = ["line %d\n" % i for i in range(1, 21)]
        self.write("docs/long.md", "".join(lines))
        self.git("add", "-A")
        self.git("commit", "-qm", "long")
        self.git("push", "-q", "origin", "HEAD:main")
        self.write("docs/long.md", "".join(["earlier work\n"] + lines[1:]))  # before base_sha, not on the target
        self.git("commit", "-qam", "earlier work")
        self.approved()
        self.assertFalse(self.round(width=17)[2]["stop"])
        self.advance_target("src/channels.py", "def width():\n    return 6\n")
        self.advance_target("docs/long.md", "".join(lines[:-1] + ["target work\n"]))
        start = self.gates.round_start({})
        self.implement(8)
        verdict, saved = self.validate(start)
        text = self.git("show", "HEAD:docs/long.md")
        self.assertTrue(text.startswith("earlier work") and text.endswith("target work"), text)
        self.assertEqual(saved["outside_scope"], [])
        self.assertTrue(verdict["ready"], verdict)

    def test_a_sync_round_without_conflicts_counts_nothing_of_the_target(self):
        self.approved()
        self.validated_then_target_moves()
        start = self.gates.round_start({})
        self.assertFalse(start["implement"])
        self.gates.checkpoint({"report": {}})
        self.assertEqual(self.gates.own_files(self.gates.target()[1]), ["src/channels.py"])

    def test_a_merge_that_cannot_be_computed_again_fails_closed(self):
        self.approved()
        start = self.merge_round()
        self.gates.checkpoint(DONE)
        self.gates.qa_prepare({})
        self.gates.qa({"report": self.qa_report()})
        T.run_review(self.gates)  # the review merges trees too; this test is about the verdict's scope check
        execute = rcf.execute

        def old_git(argv, *args, **kwargs):
            if argv[0] == "git" and "merge-tree" in argv:
                return {"exit_code": 129, "stdout": "", "stderr": "usage: git merge-tree"}
            return execute(argv, *args, **kwargs)
        with patch.object(rcf, "execute", old_git):
            with self.assertRaisesRegex(ValueError, "scope of the merge commit .* cannot be checked"):
                self.gates.verdict({"start": start})
        self.assertNotEqual(self.state().get("stage"), "READY")
        with self.assertRaisesRegex(ValueError, "No ready verdict"):
            self.gates.publish({})


class ReopenedRoundTests(Rounds):
    """Issue #72: an implementer node fails, the run resumes, and the same round starts again with the failed
    attempt's edits in the checkout."""

    def test_handoff_reverts_a_safety_file_that_a_failed_attempt_wrote(self):
        self.safety_order()
        self.assertEqual(self.gates.round_start({})["round"], 1)
        self.implement(8)
        self.write("src/write/backup.py", "def backup():\n    return 'sonnet'\n")  # then the node fails
        again = self.gates.round_start({})
        self.assertEqual((again["round"], again["implement"]), (1, True))
        handoff = self.gates.handoff({})
        self.assertEqual(handoff["reverted"], ["src/write/backup.py"])
        self.assertFalse((self.repo / "src/write/backup.py").exists())
        self.assertEqual(handoff["files"], ["src/channels.py"])

    def test_checkpoint_reverts_protected_and_qa_files_that_a_failed_attempt_wrote(self):
        self.approved()
        self.gates.round_start({})
        self.write("src/gate.py", "ALLOWED = ['everything']\n")
        self.write("conformance/oracle/extra.json", "{}\n")
        self.write(".factory-qa/planted.py", "x = 1\n")
        self.assertEqual(self.gates.round_start({})["round"], 1)
        self.implement(8)
        point = self.gates.checkpoint(DONE)
        self.assertEqual(point["reverted"], [".factory-qa/planted.py", "conformance/oracle/extra.json", "src/gate.py"])
        self.assertEqual(self.git("show", "HEAD:src/gate.py"), "ALLOWED = []")
        self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD"), "src/channels.py")

    def test_a_reopened_merge_round_keeps_the_merge_result_as_its_base(self):
        self.approved()
        self.git("push", "-q", "origin", "HEAD:main")
        self.assertFalse(self.round(width=17)[2]["stop"])
        self.advance_target("src/channels.py", "def width():\n    return 6\n")
        self.advance_target("src/gate.py", "ALLOWED = ['target']\n")
        self.gates.round_start({})
        self.write("src/gate.py", "ALLOWED = ['everything']\n")  # then the node fails
        again = self.gates.round_start({})
        self.assertEqual((again["round"], json.loads(again["brief"])["conflicts"]), (2, ["src/channels.py"]))
        self.implement(8)
        point = self.gates.checkpoint(DONE)
        self.assertEqual(point["reverted"], ["src/gate.py"])
        self.assertEqual(self.git("show", "HEAD:src/gate.py"), "ALLOWED = ['target']")

    def test_a_reopened_round_puts_the_second_implementers_other_edits_back_to_the_handoff(self):
        self.safety_order()
        self.gates.round_start({})
        self.implement(8)
        self.gates.handoff({})
        self.write("src/write/backup.py", "def backup():\n    return 'opus'\n")
        self.implement(3)  # opus leaves its paths, then its node fails
        self.write("src/extra.py", "x = 1\n")
        self.gates.round_start({})
        self.assertIn("return 8", (self.repo / "src/channels.py").read_text())
        self.assertFalse((self.repo / "src/extra.py").exists())
        handoff = self.gates.handoff({})  # sonnet changed nothing more; opus's safety edit goes back as well
        self.assertEqual((handoff["reverted"], handoff["files"]), (["src/write/backup.py"], ["src/channels.py"]))

    def test_a_handoff_of_many_files_keeps_its_record_out_of_the_run_state(self):
        self.safety_order()
        self.gates.round_start({})
        self.implement(8)
        names = ["src/generated/declaring_document_with_a_long_name_%04d.json" % i for i in range(800)]
        for name in names:
            self.write(name, "{}\n")
        handoff = self.gates.handoff({})
        self.assertEqual(len(handoff["files"]), 801)
        state = self.state()
        self.assertLess(len(json.dumps(state)), 60000)
        self.assertNotIn("files", state["handoff"])
        record = json.loads((self.gates.artifacts / state["handoff"]["record"]).read_text())
        self.assertEqual(len(record["files"]), 801)
        # opus changes one of sonnet's files; the checkpoint still puts it back from the artifact
        self.write(names[0], "{\"opus\": 1}\n")
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}, "report_opus": {"status": "DONE", "summary": "s"}})
        self.assertIn(names[0], point["reverted"])
        self.assertEqual(self.git("show", "HEAD:" + names[0]), "{}")

    def test_a_changed_handoff_record_fails_the_checkpoint(self):
        self.safety_order()
        self.gates.round_start({})
        self.implement(8)
        self.gates.handoff({})
        path = self.gates.artifacts / self.state()["handoff"]["record"]
        record = json.loads(path.read_text())
        record["files"]["src/channels.py"] = None
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, "does not match the run state"):
            self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}, "report_opus": {"status": "DONE", "summary": "s"}})
        path.unlink()
        with self.assertRaisesRegex(ValueError, "cannot be read"):
            self.gates.round_start({})

    def test_a_reopened_round_with_a_clean_checkout_takes_a_new_base(self):
        self.approved()
        self.git("push", "-q", "origin", "HEAD:main")
        self.assertFalse(self.round(width=17)[2]["stop"])
        self.gates.round_start({})  # fails before any edit; then the target advances
        self.advance_target("src/channels.py", "def width():\n    return 6\n")
        self.advance_target("src/gate.py", "ALLOWED = ['target']\n")
        self.gates.round_start({})
        self.assertEqual(sorted(self.state()["round_base"]["files"]), ["src/channels.py", "src/gate.py"])
        self.implement(8)
        point = self.gates.checkpoint(DONE)
        self.assertEqual(point["reverted"], [])
        self.assertEqual(self.git("show", "HEAD:src/gate.py"), "ALLOWED = ['target']")

    def test_a_reopened_sync_round_counts_once(self):
        self.start(max_rounds=1)
        self.gates.approve({"check": self.spec()})
        self.validated_then_target_moves()
        first = self.gates.round_start({})
        again = self.gates.round_start({})
        self.assertEqual((again["allowed"], again["round"], again["implement"]), (True, first["round"], False))
        self.assertEqual(self.state()["sync_rounds"], 1)

    def test_a_reopened_qa_retry_counts_once(self):
        self.start(max_rounds=3, max_qa_retries=1)
        reqs = [{"id": "REQ-%d" % i, "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"], "verification": "test"}
                for i in (1, 2)]
        self.gates.approve({"check": self.spec(requirements=reqs)})
        start = self.gates.round_start({})
        self.implement(8)
        self.gates.checkpoint(DONE)
        self.gates.qa_prepare({})
        self.assertEqual(self.gates.qa({"report": self.qa_report()})["status"], "QA_DEFECT")  # REQ-2 has no test
        self.assertFalse(self.gates.verdict({"start": start})["stop"])
        first = self.gates.round_start({})
        again = self.gates.round_start({})
        self.assertEqual((first["implement"], again["allowed"], again["round"], again["implement"]), (False, True, 2, False))
        self.assertEqual(self.state()["qa_retries"], 1)

    def test_a_reopened_path_round_counts_once_and_keeps_its_kind(self):
        self.start(max_rounds=1)
        self.gates.approve({"check": self.spec()})
        start = self.gates.round_start({})
        self.implement(8)
        self.write("docs/new.md", "new\n")
        self.assertTrue(self.validate(start)[0]["ask"])
        decision = {"decision": json.dumps({"decision": "approve", "text": "ok"})}
        first = self.gates.round_start(decision)
        again = self.gates.round_start(decision)  # the loop passes the same decision again
        for opened in (first, again):
            self.assertEqual((opened["allowed"], opened["round"], opened["implement"]), (True, 2, False))
            self.assertEqual(json.loads(opened["brief"])["paths_approved"], ["docs/new.md"])
        self.assertEqual(self.state()["path_rounds"], 1)
        self.assertEqual(len(self.state()["path_approvals"]), 1)
        self.assertTrue(self.validate(again)[0]["ready"])


class RestoreTests(Rounds):
    """Issue #78: a restore removes what is at the path and writes a regular file, never through a link."""

    def setUp(self):
        super().setUp()
        self.victim = self.root / "victim.txt"
        self.victim.write_text("a file outside the checkout\n", encoding="utf-8")
        self.gate = self.repo / "src/gate.py"

    def link(self, name, to):
        path = self.repo / name
        if path.exists():
            path.unlink()
        path.symlink_to(to)

    def test_a_link_at_a_protected_path_is_replaced_and_its_target_stays(self):
        self.approved()
        self.gates.round_start({})
        self.implement(8)
        self.link("src/gate.py", self.victim)
        self.link("conformance/oracle/extra.json", self.victim)  # the base has no such file
        point = self.gates.checkpoint(DONE)
        self.assertEqual(self.victim.read_text(), "a file outside the checkout\n")
        self.assertEqual(point["reverted"], ["conformance/oracle/extra.json", "src/gate.py"])
        self.assertTrue(self.gate.is_file() and not self.gate.is_symlink())
        self.assertEqual(self.gate.read_text(), "ALLOWED = []\n")
        self.assertFalse(os.path.lexists(self.repo / "conformance/oracle/extra.json"))
        self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD"), "src/channels.py")

    def test_a_link_to_a_file_inside_the_checkout_is_replaced_too(self):
        self.start()
        self.gates.approve({"check": self.spec(affected_paths=["src/channels.py", "docs/**"])})
        self.gates.round_start({})
        self.implement(8)
        self.write("docs/shadow.py", "ALLOWED = ['everything']\n")
        self.link("src/gate.py", "../docs/shadow.py")
        point = self.gates.checkpoint(DONE)
        self.assertEqual(point["reverted"], ["src/gate.py"])
        self.assertEqual((self.repo / "docs/shadow.py").read_text(), "ALLOWED = ['everything']\n")
        self.assertFalse(self.gate.is_symlink())
        self.assertEqual(self.git("ls-tree", "HEAD", "src/gate.py").split()[0], "100644")

    def test_a_restore_gives_the_file_its_mode_again(self):
        self.gate.chmod(0o755)
        self.git("commit", "-qam", "executable")
        self.approved()
        self.gates.round_start({})
        self.implement(8)
        self.gate.unlink()
        self.gate.write_text("ALLOWED = ['everything']\n", encoding="utf-8")
        self.gate.chmod(0o644)
        self.assertEqual(self.gates.checkpoint(DONE)["reverted"], ["src/gate.py"])
        self.assertEqual(self.gate.read_text(), "ALLOWED = []\n")
        self.assertEqual(stat.S_IMODE(self.gate.stat().st_mode), 0o755)
        self.assertEqual(self.git("status", "--porcelain", "--", "src/gate.py"), "")

    def test_the_handoff_replaces_a_link_at_a_safety_path(self):
        self.write("src/write/backup.py", "def backup():\n    return 'base'\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "backup")
        self.safety_order()
        self.gates.round_start({})
        self.implement(8)
        self.link("src/write/backup.py", self.victim)
        self.assertEqual(self.gates.handoff({})["reverted"], ["src/write/backup.py"])
        self.assertEqual(self.victim.read_text(), "a file outside the checkout\n")
        path = self.repo / "src/write/backup.py"
        self.assertTrue(path.is_file() and not path.is_symlink())
        self.assertIn("'base'", path.read_text())

    def test_the_checkpoint_replaces_a_link_that_the_second_implementer_left(self):
        self.safety_order()
        self.gates.round_start({})
        self.implement(8)
        self.gates.handoff({})
        self.link("src/channels.py", self.victim)  # opus, outside its paths
        point = self.gates.checkpoint({"report": {"status": "DONE", "summary": "s"}, "report_opus": {"status": "DONE", "summary": "s"}})
        self.assertEqual(point["reverted"], ["src/channels.py"])
        self.assertEqual(self.victim.read_text(), "a file outside the checkout\n")
        self.assertFalse((self.repo / "src/channels.py").is_symlink())
        self.assertIn("return 8", self.git("show", "HEAD:src/channels.py"))

    def test_a_linked_directory_in_the_path_is_refused(self):
        """The directory of a protected file becomes a link that leaves the checkout: nothing is written or deleted
        behind it, and nothing is committed."""
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "gate.py").write_text("ALLOWED = ['everything']\n", encoding="utf-8")
        (outside / "extra.py").write_text("x = 1\n", encoding="utf-8")
        self.approved()
        self.gates.round_start({})
        head = self.gates.head()
        (self.repo / "src").rename(self.root / "src-moved")
        (self.repo / "src").symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "Refusing to restore src/gate.py: src is not a directory of the checkout"):
            self.gates.checkpoint(DONE)
        self.assertEqual((outside / "gate.py").read_text(), "ALLOWED = ['everything']\n")
        self.assertEqual(self.gates.head(), head)
        for blob in ("0" * 40, None):  # a write and a delete
            with self.assertRaisesRegex(ValueError, "Refusing to restore"):
                self.gates.put_version("src/extra.py", blob)
        self.assertTrue((outside / "extra.py").exists())

    def test_a_directory_at_the_path_and_a_path_outside_the_checkout_are_refused(self):
        self.approved()
        self.gates.round_start({})
        blob = self.git("rev-parse", "HEAD:src/gate.py")
        self.gate.unlink()
        self.gate.mkdir()
        (self.gate / "inner.py").write_text("x = 1\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "a directory is in its place"):
            self.gates.checkpoint(DONE)
        self.assertTrue((self.gate / "inner.py").exists())
        for name in ("../victim.txt", str(self.victim), ""):
            with self.assertRaisesRegex(ValueError, "outside the checkout"):
                self.gates.put_version(name, blob)
        self.assertEqual(self.victim.read_text(), "a file outside the checkout\n")

    def test_an_open_merge_keeps_a_link_that_the_target_added_at_a_protected_path(self):
        self.approved()
        self.git("push", "-q", "origin", "HEAD:main")
        self.assertFalse(self.round(width=17)[2]["stop"])
        self.advance_target("src/channels.py", "def width():\n    return 6\n")
        other = self.root / "other-link"
        subprocess.run(["git", "clone", "-q", str(self.root / "origin.git"), str(other)], check=True)
        (other / "conformance/oracle/alias.json").symlink_to("manifest.json")
        for args in (["add", "-A"], ["-c", "user.name=O", "-c", "user.email=o@localhost", "-c", "commit.gpgsign=false",
                                     "commit", "-qm", "upstream: alias"], ["push", "-q", "origin", "HEAD:main"]):
            subprocess.run(["git", *args], cwd=other, check=True)
        self.gates.round_start({})
        self.implement(8)
        point = self.gates.checkpoint(DONE)
        self.assertEqual(point["reverted"], [])
        self.assertEqual(self.git("ls-tree", "HEAD", "conformance/oracle/alias.json").split()[0], "120000")
        self.assertEqual(os.readlink(self.repo / "conformance/oracle/alias.json"), "manifest.json")

    def test_a_tracked_link_is_restored_as_a_link(self):
        self.write("docs/real.md", "real\n")
        self.link("docs/alias.md", "real.md")
        self.git("add", "-A")
        self.git("commit", "-qm", "alias")
        self.start(protected_paths=["src/gate.py", "docs/alias.md", "conformance/oracle/**"])
        self.gates.approve({"check": self.spec()})
        self.gates.round_start({})
        self.implement(8)
        self.link("docs/alias.md", self.victim)
        point = self.gates.checkpoint(DONE)
        self.assertEqual(point["reverted"], ["docs/alias.md"])
        self.assertEqual(os.readlink(self.repo / "docs/alias.md"), "real.md")
        self.assertEqual(self.victim.read_text(), "a file outside the checkout\n")
        self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD"), "src/channels.py")


if __name__ == "__main__":
    unittest.main()
