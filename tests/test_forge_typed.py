"""Issue #201: the Python port of forge(), the repository rule and the actor check. archon and gh are faked."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import forgefake as F  # noqa: E402
import test_rcf as T  # noqa: E402

rcf = T.rcf
TOKEN = "tok-invented-0123456789-typed"


def ran(stdout, code=0):
    return {"exit_code": code, "stdout": stdout, "stderr": "", "timed_out": False}


def ok(op, value):
    return json.dumps({"ok": True, "result": {"op": op, "value": value}})


class ArchonForgeTests(unittest.TestCase):
    def call(self, stdout, code=0):
        self.seen = {}

        def fake(argv, cwd, **kwargs):
            data = Path(argv[-1])
            self.seen.update(argv=argv, data=data, request=json.loads(data.read_text()),
                             mode=stat.S_IMODE(data.stat().st_mode))
            return ran(stdout, code)
        with patch.dict(os.environ, {"ARCHON_CLI_COMMAND": json.dumps(["the-archon", "--x"])}), \
                patch.object(rcf, "execute", fake):
            return rcf.archon_forge(Path("."), "pr.ready", {"ref": "private words"})

    def test_the_request_travels_in_a_private_file_that_is_removed(self):
        self.assertEqual(self.call(ok("pr.ready", {"n": 1})), {"n": 1})
        self.assertEqual(self.seen["argv"][:6], ["the-archon", "--x", "forge", "pr.ready", "--json", "--data-file"])
        self.assertNotIn("private words", " ".join(self.seen["argv"]))
        self.assertEqual((self.seen["request"], self.seen["mode"]), ({"ref": "private words"}, 0o600))
        self.assertFalse(self.seen["data"].exists())

    def test_the_file_is_removed_when_the_command_does_not_run(self):
        seen = []

        def fake(argv, cwd, **kwargs):
            seen.append(Path(argv[-1]))
            raise FileNotFoundError("archon")
        with patch.object(rcf, "execute", fake), self.assertRaisesRegex(ValueError, "did not run"):
            rcf.archon_forge(Path("."), "pr.ready", {})
        self.assertFalse(seen[0].exists())

    def test_exit_2_with_an_ok_answer_is_done(self):
        self.assertIsNone(self.call(ok("pr.ready", None), code=2))

    def test_an_ok_answer_of_a_command_that_did_not_end_normally_fails(self):
        for code in (1, None):  # None: the command ran out of time
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, "did not end normally"):
                self.call(ok("pr.ready", None), code=code)

    def test_every_other_answer_fails_closed(self):
        refused = json.dumps({"ok": False, "error": {"kind": "forbidden", "message": "no"},
                              "mutation": {"outcome": "unknown"}})
        for stdout, message in ((refused, "unknown: forbidden: no"), ("", "gave no answer"), ("not json", "gave no answer"),
                                ("[]", "gave no answer"), (json.dumps({"ok": "yes"}), "gave no answer"),
                                (ok("pr.draft", {}), "another operation"), (json.dumps({"ok": True}), "another operation")):
            with self.subTest(stdout=stdout), self.assertRaisesRegex(ValueError, message):
                self.call(stdout, code=1)


class RepositoryTests(unittest.TestCase):
    OTHER = {"host": "example.invalid", "path": "someone/else"}
    URL = "https://x:secret@example.invalid/owner/project.git"

    def setUp(self):
        rcf.FORGE_MEMO.clear()
        temp = tempfile.TemporaryDirectory(prefix="rcf-typed-")
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "remote", "add", "origin", self.URL], cwd=self.repo, check=True)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("ARCHON_RUN_REPOSITORY", None)

    def find(self, source=None, remote="origin", repos=None, **forge):
        rcf.FORGE_MEMO.clear()
        self.forge = F.Forge(rcf.execute, **forge)
        self.forge.repos = repos or {}
        if source is not None:
            os.environ["ARCHON_RUN_REPOSITORY"] = json.dumps(source)
        with patch.object(rcf, "execute", self.forge):
            return rcf.forge_repository(self.repo, remote)

    def test_the_runs_repository_must_be_the_one_the_remote_pushes_to(self):
        upper = {"host": "EXAMPLE.invalid", "path": "Owner/Project"}
        self.assertEqual(self.find({"repo": upper}), upper)
        self.assertEqual(self.find({"remote": "ssh://other-spelling"}), F.REPO)
        self.assertEqual(self.forge.of("resolve")[-1], {"remote": "ssh://other-spelling"})
        for source, repos in (({"repo": self.OTHER}, {}), ({"remote": "ssh://elsewhere"}, {"ssh://elsewhere": self.OTHER})):
            with self.subTest(source=source), self.assertRaisesRegex(
                    ValueError, "run's repository is example.invalid/someone/else.*pushes to example.invalid/owner"):
                self.find(source, repos=repos)

    def test_a_push_url_of_another_repository_is_what_counts(self):
        subprocess.run(["git", "remote", "set-url", "--push", "origin", "ssh://elsewhere"], cwd=self.repo, check=True)
        with self.assertRaisesRegex(ValueError, "pushes to example.invalid/someone/else"):
            self.find({"repo": F.REPO}, repos={"ssh://elsewhere": self.OTHER})

    def test_without_a_run_repository_the_remote_names_it(self):
        self.assertEqual(self.find(), F.REPO)
        os.environ["ARCHON_RUN_REPOSITORY"] = ""
        self.assertEqual(self.find(), F.REPO)
        os.environ["ARCHON_RUN_REPOSITORY"] = "null"
        self.assertEqual(self.find(), F.REPO)

    def test_a_missing_or_unknown_remote_is_refused_without_showing_the_url(self):
        with self.assertRaisesRegex(ValueError, "There is no remote nowhere"):
            self.find(remote="nowhere")
        rcf.FORGE_MEMO.clear()
        with patch.object(rcf, "archon_forge", return_value={"kind": "none"}), self.assertRaises(ValueError) as caught:
            rcf.forge_repository(self.repo, "origin")
        self.assertIn("does not resolve", str(caught.exception))
        self.assertNotIn("secret", str(caught.exception))

    def test_a_pr_url_gives_its_reference(self):
        with patch.object(rcf, "execute", F.Forge()):
            self.assertEqual(rcf.pr_ref_from_url(self.repo, F.pr_url(7)), {"repo": F.REPO, "number": 7})
        with patch.object(rcf, "archon_forge", return_value={"kind": "resolved", "repo": F.REPO}), \
                self.assertRaisesRegex(ValueError, "Not a pull request URL"):
            rcf.pr_ref_from_url(self.repo, "https://example.invalid/owner/project")


class ActorTests(unittest.TestCase):
    def setUp(self):
        rcf.FORGE_MEMO.clear()
        self.addCleanup(rcf.FORGE_MEMO.clear)

    def call(self, token=TOKEN, login=F.LOGIN, gh_login=F.LOGIN, **forge):
        def gh(argv, *args, **kwargs):
            return ran(gh_login + "\n", 0 if gh_login else 1)
        self.forge = F.Forge(gh, login=login, **forge)
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": token}), patch.object(rcf, "execute", self.forge):
            return rcf.forge_call(Path("."), F.REPO, "pr.ready", {"ref": {"repo": F.REPO, "number": 1}})

    def ops(self):
        return [op for op, _ in self.forge.calls]

    def test_the_automation_account_may_write_and_logins_ignore_case(self):
        self.call(login="Automation-Account")
        self.assertEqual(self.ops(), ["actor.self", "pr.ready"])

    def test_another_account_stops_before_the_write(self):
        with self.assertRaisesRegex(ValueError, "acts as owner on example.invalid/owner/project, not as the automation "
                                                "account automation-account; nothing was written"):
            self.call(login="owner")
        self.assertEqual(self.ops(), ["actor.self"])

    def test_an_unreadable_account_stops_before_the_write(self):
        with self.assertRaisesRegex(ValueError, "forbidden"):
            self.call(fail={"actor.self"})
        self.assertEqual(self.ops(), ["actor.self"])
        rcf.FORGE_MEMO.clear()
        with self.assertRaisesRegex(ValueError, "FACTORY_GH_TOKEN's login could not be read"):
            self.call(gh_login="")
        self.assertEqual(self.ops(), ["actor.self"])

    def test_without_the_token_any_account_passes(self):
        self.call(token="", login="owner", gh_login="")
        self.assertEqual(self.ops(), ["actor.self", "pr.ready"])

    def test_one_process_reads_the_account_once(self):
        forge = F.Forge()
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": ""}), patch.object(rcf, "execute", forge):
            for _ in range(2):
                rcf.set_pr_draft(Path("."), {"repo": F.REPO, "number": 1}, True)
        self.assertEqual([op for op, _ in forge.calls], ["actor.self", "pr.draft", "pr.draft"])


if __name__ == "__main__":
    unittest.main()
