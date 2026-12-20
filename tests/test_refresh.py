"""Issue #290: the refresh keeps open factory PRs current with a signed merge of the target. gh and Archon's list of
live runs are faked; git, the remote, the signatures, the checks and the push are real."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import forgefake as F  # noqa: E402
import test_rcf as T  # noqa: E402
import refresh  # noqa: E402

rcf = refresh.rcf  # the module the refresh uses; test_rcf loads a second copy
ROOT = T.SHARED.parent
URL = "https://example.invalid/pull/7"
# Fails when the merged tree holds the file FAIL. Its output names where it ran and which variables it got.
CHECK = ("import os, pathlib, sys\nprint('ran in ' + os.getcwd())\nprint('variables ' + ' '.join(sorted(os.environ)))\n"
         "sys.exit(pathlib.Path('FAIL').exists())")
QUEUE = [{"type": "pull_request", "parameters": {}}, {"type": "merge_queue", "parameters": {"merge_method": "MERGE"}}]


def answer(argv, out="", code=0, err=""):
    return {"argv": argv, "exit_code": code, "stdout": out, "stderr": err, "timed_out": False}


def checked_policy(**overrides):
    return T.policy(**{"checks": [{"id": "unit", "argv": [T.PY, "-c", CHECK], "timeout_seconds": 60}], **overrides})


class RefreshRepo(T.Repo):
    """A target branch main and one result branch whose commit the automation identity signed."""
    BRANCH = "archon/task-rcf-deliver-7"
    POLICY = None

    def setUp(self):
        super().setUp()
        home = patch.dict(os.environ, {"ARCHON_HOME": str(self.root / "archon-home")})
        home.start()
        self.addCleanup(home.stop)
        os.environ.pop("FACTORY_GH_TOKEN", None)  # the fixture's remote is a folder; test_forge_identity sets a token
        self.live = patch.object(rcf, "live_run_paths", return_value=set())
        self.live_runs = self.live.start()
        self.addCleanup(self.live.stop)
        self.git("switch", "-q", "main")
        self.write(".archon/radio-cps-factory.json", json.dumps(self.POLICY or checked_policy()))
        self.write("docs/notes.md", "a\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "notes")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "-c", self.BRANCH)
        self.write("docs/notes.md", "a\nbranch line\n")
        self.signed("branch note")
        self.git("push", "-q", "origin", self.BRANCH)
        self.git("switch", "-q", "main")
        self.logs = self.root / "logs"

    def signed(self, message, key=None):
        self.git("add", "-A")
        self.git("-c", "user.name=Automation", "-c", "user.email=auto@localhost", "-c", "gpg.format=ssh", "-c",
                 "user.signingkey=" + str(key or self.keys / "automation"), "commit", "-q", "-S", "-m", message)

    def advance_main(self, files=None, attributes=True):
        """Someone else's unsigned commit on the target: a new note, merged by union unless attributes is False."""
        other = self.root / "other"
        if not other.exists():
            subprocess.run(["git", "clone", "-q", str(self.root / "origin.git"), str(other)], check=True)
        if files is None:
            files = {"docs/notes.md": "a\nmain line\n"}
            if attributes:
                files[".gitattributes"] = "docs/notes.md merge=union\n"
        for name, text in files.items():
            (other / name).parent.mkdir(parents=True, exist_ok=True)
            (other / name).write_text(text, encoding="utf-8")
        for args in (["pull", "-q", "--ff-only"], ["add", "-A"],
                     ["-c", "user.name=O", "-c", "user.email=o@localhost", "-c", "commit.gpgsign=false", "commit", "-qm",
                      "main change"], ["push", "-q", "origin", "HEAD:main"]):
            subprocess.run(["git", *args], cwd=other, check=True)

    def origin(self, *args):
        return subprocess.run(["git", *args], cwd=self.root / "origin.git", check=True, capture_output=True,
                              text=True).stdout.strip()

    def remote_head(self, branch=None):
        return self.origin("rev-parse", "refs/heads/" + (branch or self.BRANCH))

    def pr(self, **changes):
        base = {"number": 7, "url": URL, "headRefName": self.BRANCH, "headRefOid": self.remote_head(),
                "isCrossRepository": False, "isDraft": True, "labels": [], "mergeable": "MERGEABLE"}
        base.update(changes)
        return base

    def view(self, **changes):
        """The JSON of `gh pr view` after the push: the PR is a draft, its head is the remote branch, its check passed."""
        base = {**self.pr(), "baseRefName": "main", "mergeStateStatus": "DRAFT",
                "statusCheckRollup": [{"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS"}]}
        base.update(changes)
        return base

    def fake(self, prs, rules=(), codes=None, fail=(), login=F.LOGIN, views=({},)):
        """rcf.execute with a gh that records its calls, and a forge. codes: exit codes per gh subcommand ("pr edit",
        ...), each a list used up call by call. fail: forge operations that are refused. login: the forge's account.
        views: the changes to self.view() that `gh pr view` answers with, one per call (the last repeats)."""
        real, codes = rcf.execute, {k: list(v) for k, v in (codes or {}).items()}
        self.calls, self.options, views = [], [], list(views)
        rcf.FORGE_MEMO.clear()

        def run(argv, *args, **kwargs):
            self.calls.append(argv)
            self.options.append(kwargs)
            if argv[0] != "gh":
                return real(argv, *args, **kwargs)
            name = " ".join(argv[1:3])
            code = codes[name].pop(0) if codes.get(name) else 0
            if argv[1] == "api":
                return answer(argv, "" if rules is None else json.dumps(list(rules)), 1 if rules is None else 0)
            if name == "pr list":  # only the fields named after --json, as gh gives them
                fields = argv[argv.index("--json") + 1].split(",")
                listed = [{k: v for k, v in pr.items() if k in fields} if isinstance(pr, dict) else pr for pr in prs]
                return answer(argv, json.dumps(listed), code, "gh: refused" if code else "")
            if name == "pr view":
                return answer(argv, json.dumps(self.view(**(views.pop(0) if len(views) > 1 else views[0]))))
            return answer(argv, "", code, "gh: refused" if code else "")
        self.forge = F.Forge(run, fail=fail, login=login)
        return patch.object(rcf, "execute", self.forge)

    def refresh(self, prs=None, rules=(), codes=None, fail=(), login=F.LOGIN, views=({},), **options):
        """One refresh with the fakes. The wait for the checks passes on a fake clock: self.naps holds its sleeps."""
        self.now, self.naps = 0.0, []

        def sleep(seconds):
            self.naps.append(seconds)
            self.now += seconds
        with self.fake([self.pr()] if prs is None else prs, rules, codes, fail, login, views):
            return refresh.refresh_prs(self.repo, logs=self.logs, sleep=sleep, clock=lambda: self.now, **options)

    def comments(self):
        return [request["body"] for request in self.forge.of("comment.upsert")]

    def gh(self, *words):
        return [a for a in self.calls if a[0] == "gh" and a[1:1 + len(words)] == list(words)]

    def assert_untouched(self, before):
        self.assertEqual(self.remote_head(), before)
        self.assertEqual((self.gh("pr", "edit"), self.forge.writes()), ([], []))


class RefreshTests(RefreshRepo):
    def test_a_clean_merge_with_passing_checks_is_signed_and_pushed(self):
        before = self.remote_head()
        self.advance_main()
        found = self.refresh()
        self.assertEqual((found["refreshed"], found["errors"], found["labelled"]), ([URL], [], []))
        head = self.remote_head()
        self.assertEqual(self.origin("log", "-1", "--format=%P", head).split(), [before, self.remote_head("main")])
        self.assertEqual(self.origin("show", head + ":docs/notes.md"), "a\nbranch line\nmain line")
        self.git("fetch", "-q", "origin")
        self.assertEqual(self.git("-c", "gpg.ssh.allowedSignersFile=" + str(self.keys / "allowed_signers"),
                                  "log", "-1", "--format=%G? %an", head), "G Automation")
        log = (self.logs / "7" / "unit.log").read_text(encoding="utf-8")
        ran = Path(log.split("ran in ", 1)[1].splitlines()[0])
        self.assertNotIn(self.repo, [ran, *ran.parents])
        self.assertFalse(ran.exists())  # the temporary clone is gone
        variables = log.split("variables ", 1)[1].splitlines()[0].split()
        self.assertNotIn("FACTORY_SIGNING_CONFIG", variables)
        self.assertNotIn("RCF_TEST_DENY", variables)
        self.assertEqual(self.git("for-each-ref", "refs/rcf-refresh"), "")
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)
        self.assertEqual(self.gh("pr", "edit"), [])
        # The target moves again: the branch now holds the factory's merge and the target's unsigned commits.
        self.advance_main({"docs/other.md": "x\n"})
        self.assertEqual(self.refresh()["refreshed"], [URL])

    def test_a_conflict_labels_the_pr_and_pushes_nothing(self):
        before = self.remote_head()
        self.advance_main(attributes=False)
        found = self.refresh()
        self.assertEqual(found["conflicts"], [{"pr": URL, "files": ["docs/notes.md"]}])
        self.assertEqual((found["refreshed"], found["labelled"], found["errors"]), ([], [URL], []))
        self.assertEqual(self.remote_head(), before)
        self.assertEqual(self.gh("pr", "edit"), [["gh", "pr", "edit", URL, "--add-label", "factory:conflict"]])
        comment, = self.forge.of("comment.upsert")
        marker = "<!-- rcf-refresh " + self.remote_head("main") + " -->"  # the target it conflicts with
        self.assertEqual((comment["ref"], comment["marker"]), ({"repo": F.REPO, "number": 7}, marker))
        self.assertEqual(comment["body"].split("\n")[0], marker)
        self.assertIn("docs/notes.md", comment["body"])

    def test_failing_checks_label_the_pr_and_push_nothing(self):
        before = self.remote_head()
        self.advance_main({"FAIL": "x\n"})
        found = self.refresh([self.pr(isDraft=False)])
        self.assertEqual(found["check_failures"], [{"pr": URL, "checks": ["unit"]}])
        self.assertEqual((found["refreshed"], found["labelled"], found["errors"]), ([], [URL], []))
        self.assertEqual((self.remote_head(), self.forge.of("pr.draft")), (before, []))
        self.assertIn("    unit", self.comments()[0])
        self.assertNotIn("ran in", self.comments()[0])  # check output stays on the machine

    def assert_foreign(self, commit):
        """commit() adds one commit to the branch; the refresh must then leave the branch alone."""
        self.git("switch", "-q", self.BRANCH)
        commit()
        self.git("push", "-q", "origin", self.BRANCH)
        self.git("switch", "-q", "main")
        before = self.remote_head()
        found = self.refresh()
        self.assertEqual((found["skipped"], found["candidates"], found["errors"]),
                         ([{"pr": URL, "reason": "foreign-commits"}], [], []))
        self.assert_untouched(before)

    def other_key(self, accepted):
        key = self.root / "other-key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        if accepted:
            with (self.keys / "allowed_signers").open("a", encoding="utf-8") as allowed:
                allowed.write("other@localhost " + key.with_name("other-key.pub").read_text(encoding="utf-8"))
        return key

    def test_a_branch_with_an_unsigned_commit_is_left_alone(self):
        self.advance_main()

        def by_hand():
            self.write("src/channels.py", "# by hand\n")
            self.git("commit", "-qam", "by hand")
        self.assert_foreign(by_hand)

    def test_a_branch_with_a_commit_of_another_accepted_key_is_left_alone(self):
        self.advance_main()
        key = self.other_key(accepted=True)

        def by_another():
            self.write("src/channels.py", "# another key\n")
            self.signed("by another key", key)
        self.assert_foreign(by_another)

    def test_a_branch_with_a_merge_made_by_hand_is_left_alone(self):
        self.advance_main({"docs/first.md": "x\n"})

        def hand_merge():
            self.git("fetch", "-q", "origin")
            self.git("-c", "commit.gpgsign=false", "merge", "-q", "--no-ff", "-m", "by hand", "origin/main")
            self.advance_main({"docs/other.md": "x\n"})  # behind again
        self.assert_foreign(hand_merge)

    def test_an_identity_that_cannot_verify_is_an_error_not_a_foreign_branch(self):
        before = self.remote_head()
        self.advance_main()
        allowed = self.keys / "allowed_signers"
        key = self.other_key(accepted=False)
        allowed.write_text("other@localhost " + key.with_name("other-key.pub").read_text(encoding="utf-8"),
                           encoding="utf-8")
        for name, break_it in (("stale", lambda: None), ("missing", allowed.unlink)):
            with self.subTest(name):
                break_it()
                found = self.refresh()
                self.assertEqual((len(found["errors"]), found["skipped"], found["candidates"]), (1, [], []))
                self.assert_untouched(before)

    def test_an_error_on_one_pr_does_not_stop_the_next(self):
        self.advance_main()
        gone = self.pr(number=6, url="https://example.invalid/pull/6", headRefName=self.BRANCH + "-gone")
        found = self.refresh([gone, self.pr()])
        self.assertEqual((found["refreshed"], len(found["errors"])), ([URL], 1))
        self.assertIn("PR #6", found["errors"][0])

    @unittest.skipUnless(T.ISOLATED, "needs macOS sandbox-exec or Linux bubblewrap")
    def test_a_refresh_check_cannot_read_the_signing_key_or_the_targets_env_file(self):
        self.write(".archon/.env", "TOKEN=target-secret\n")
        secrets = [str(self.keys / "automation"), str(self.repo / ".archon" / ".env")]
        read = ("import pathlib, sys\ndef readable(p):\n    try:\n        return bool(pathlib.Path(p).read_bytes())\n"
                "    except OSError:\n        return False\nsys.exit(any(readable(p) for p in sys.argv[1:]))")
        for allow_devices in (False, True):
            with self.subTest(allow_device_access=allow_devices):
                self.advance_main({".archon/radio-cps-factory.json": json.dumps(checked_policy(
                    allow_device_access=allow_devices,
                    checks=[{"id": "unit", "argv": [T.PY, "-c", read, *secrets], "timeout_seconds": 60}]))})
                found = self.refresh()
                self.assertEqual((found["refreshed"], found["check_failures"], found["errors"]), ([URL], [], []))

    def test_a_refresh_check_is_isolated_unless_the_policy_allows_devices(self):
        for allow_devices in (False, True):
            with self.subTest(allow_device_access=allow_devices):
                self.advance_main({"docs/other.md": str(allow_devices),
                                   ".archon/radio-cps-factory.json": json.dumps(
                                       checked_policy(allow_device_access=allow_devices))})
                self.assertEqual(self.refresh()["refreshed"], [URL])
                checks = [o for a, o in zip(self.calls, self.options) if a[:2] == [T.PY, "-c"]]
                self.assertEqual([o["isolate"] for o in checks], [not allow_devices])

    def test_a_refresh_check_runs_niced_with_the_gate_marker(self):
        self.advance_main({".archon/radio-cps-factory.json": json.dumps(checked_policy(check_niceness=3, check_jobs=2))})
        self.assertEqual(self.refresh()["refreshed"], [URL])
        check = next(o for a, o in zip(self.calls, self.options) if a[:2] == [T.PY, "-c"])
        self.assertEqual(check["nice"], 3)
        self.assertEqual((check["env"]["RCF_GATE_CHECK"], check["env"]["RCF_CHECK_JOBS"]), ("1", "2"))

    def test_a_branch_of_a_live_run_is_left_alone(self):
        before = self.remote_head()
        self.advance_main()
        run = self.root / "run-worktree"
        self.git("worktree", "add", "-q", str(run), self.BRANCH)
        self.live_runs.return_value = {run}
        self.assertEqual(self.refresh()["skipped"], [{"pr": URL, "reason": "live-run"}])
        self.assert_untouched(before)
        self.live_runs.side_effect = [set(), {run}]  # the run starts while the checks run
        self.assertEqual(self.refresh()["skipped"], [{"pr": URL, "reason": "live-run"}])
        self.assert_untouched(before)
        self.live_runs.side_effect = ValueError("archon workflow runs failed")
        self.assertIn("archon workflow runs failed", self.refresh()["errors"][0])
        self.assert_untouched(before)

    def test_a_branch_deleted_while_the_checks_ran_is_not_created_again(self):
        self.advance_main()

        def merged_meanwhile(*args):
            self.origin("update-ref", "-d", "refs/heads/" + self.BRANCH)
            return []
        with patch.object(refresh.Refresh, "failed_checks", merged_meanwhile):
            found = self.refresh()
        self.assertEqual((found["skipped"], found["refreshed"]), ([{"pr": URL, "reason": "changed"}], []))
        self.assertEqual(self.origin("for-each-ref", "refs/heads/" + self.BRANCH), "")

    def test_one_refresh_of_a_repository_at_a_time(self):
        self.advance_main()
        with refresh.refresh_lock(self.repo) as held:
            self.assertTrue(held)
            found = self.refresh()
        self.assertEqual((found["locked"], found["refreshed"], self.gh()), (True, [], []))
        self.assertEqual(self.refresh()["refreshed"], [URL])

    def test_only_a_factory_pr_that_is_behind_is_touched(self):
        self.assertEqual(self.refresh()["candidates"], [])  # it has the target already, whatever GitHub says
        before = self.remote_head()
        self.advance_main()
        for pr in (self.pr(isCrossRepository=True), self.pr(headRefName="feature/x"),
                   self.pr(headRefName="archon/task-rcf-deliver-..x"), self.pr(number="7")):
            with self.subTest(pr=pr):
                found = self.refresh([pr])
                self.assertEqual((found["candidates"], found["skipped"], found["errors"]), ([], [], []))
        found = self.refresh([self.pr(labels=[{"name": "factory:conflict"}])])
        self.assertEqual(found["skipped"], [{"pr": URL, "reason": "labelled"}])
        self.assert_untouched(before)

    def test_a_dry_run_lists_and_changes_nothing(self):
        before = self.remote_head()
        self.advance_main()
        self.assertEqual(self.refresh(apply=False)["candidates"], [URL])
        self.assert_untouched(before)
        self.advance_main({"docs/notes.md": "other\n", ".gitattributes": ""})
        self.assertEqual(self.refresh(apply=False)["conflicts"][0]["files"], ["docs/notes.md"])
        self.assert_untouched(before)
        self.assertEqual([op for op, _ in self.forge.calls], ["resolve"])  # which repository gh lists

    def test_a_ready_pr_goes_back_to_draft_before_the_push_and_a_refused_undo_never_blocks_it(self):
        self.advance_main()
        found = self.refresh([self.pr(isDraft=False)], fail={"pr.draft"})
        self.assertEqual((found["refreshed"], found["drafted"], found["errors"]), ([URL], [], []))
        self.assertIn("could not be put back to draft", found["draft_errors"][0])
        self.advance_main({"docs/other.md": "x\n"})
        found = self.refresh([self.pr(isDraft=False)])
        self.assertEqual((found["refreshed"], found["drafted"]), ([URL], [URL]))
        self.assertEqual(self.forge.of("pr.draft"), [{"ref": {"repo": F.REPO, "number": 7}}])

    def test_the_draft_is_restored_before_the_push(self):
        self.advance_main()
        order = []
        with self.fake([self.pr(isDraft=False)]):
            forge = rcf.execute

            def watched(argv, *args, **kwargs):
                order.extend(word for word in ("pr.draft", "push") if word in argv)
                return forge(argv, *args, **kwargs)
            with patch.object(rcf, "execute", watched):
                refresh.refresh_prs(self.repo, logs=self.logs)
        self.assertEqual(order, ["pr.draft", "push"])

    def test_a_pr_put_back_to_draft_is_marked_ready_when_the_checks_of_the_push_pass(self):
        self.advance_main()
        found = self.refresh([self.pr(isDraft=False)],
                             views=[{"statusCheckRollup": [{"name": "unit", "status": "IN_PROGRESS"}]}, {}])
        self.assertEqual((found["readied"], found["waiting"], found["errors"], found["draft_errors"]), ([URL], [], [], []))
        self.assertEqual(self.forge.of("pr.ready"), [{"ref": {"repo": F.REPO, "number": 7}}])
        self.assertEqual(self.naps, [rcf.CI_POLL_SECONDS])
        # Marked ready by a person in the meantime: nothing to do.
        self.advance_main({"docs/other.md": "x\n"})
        found = self.refresh([self.pr(isDraft=False)], views=[{"isDraft": False}])
        self.assertEqual((found["readied"], found["waiting"], self.forge.of("pr.ready")), ([], [], []))

    def test_a_red_conflicting_labelled_unfinished_or_moved_pr_stays_a_draft_and_the_run_passes(self):
        cases = [({"statusCheckRollup": [{"name": "unit", "status": "COMPLETED", "conclusion": "FAILURE"}]},
                  "RED", ["checks-failed"]),
                 ({"mergeable": "CONFLICTING"}, "RED", ["conflict"]),
                 ({"labels": [{"name": rcf.CONFLICT_LABEL}]}, "RED", ["conflict-label"]),
                 ({"statusCheckRollup": [{"name": "unit", "status": "IN_PROGRESS"}]}, "PENDING", ["checks-pending"]),
                 ({"headRefOid": "b" * 40}, "SKIPPED", ["head-changed"])]
        for number, (view, state, reasons) in enumerate(cases):
            with self.subTest(state=state, reasons=reasons):
                # The target's policy decides how long the refresh waits.
                self.advance_main({"docs/case" + str(number) + ".md": "x\n", ".archon/radio-cps-factory.json":
                                   json.dumps(checked_policy(ci_wait_seconds=100))})
                found = self.refresh([self.pr(isDraft=False)], views=[view])
                self.assertEqual((found["refreshed"], found["drafted"], found["readied"], found["errors"]),
                                 ([URL], [URL], [], []))
                self.assertEqual((found["waiting"][0]["state"], found["waiting"][0]["reasons"]), (state, reasons))
                self.assertEqual(self.forge.of("pr.ready"), [])
                self.assertEqual(sum(self.naps), 100 if state == "PENDING" else 0)

    def test_a_refused_ready_is_recorded_and_never_fails_the_run(self):
        self.advance_main()
        found = self.refresh([self.pr(isDraft=False)], fail={"pr.ready"})
        self.assertEqual((found["refreshed"], found["readied"], found["errors"]), ([URL], [], []))
        self.assertIn("could not be marked ready", found["draft_errors"][0])

    def test_only_a_pr_this_refresh_put_back_to_draft_is_waited_for(self):
        self.advance_main()
        found = self.refresh()  # a draft already: the ready rule is the ci gate's or rcf_ready's
        self.assertEqual((found["refreshed"], found["readied"], self.gh("pr", "view")), ([URL], [], []))

    def test_the_wait_ends_before_the_refresh_deadline(self):
        self.advance_main()
        # Room for the PR itself (its 60 s check and REFRESH_PR_SECONDS) and for 200 s more, far less than ci_wait_seconds.
        room = 60 + refresh.REFRESH_PR_SECONDS + 200
        found = self.refresh([self.pr(isDraft=False)], deadline=time.monotonic() + room, views=[{"statusCheckRollup": []}])
        self.assertEqual((found["refreshed"], found["waiting"][0]["reasons"]), ([URL], ["checks-none"]))
        self.assertTrue(room - 120 < sum(self.naps) <= room)

    def test_another_account_labels_pushes_and_comments_nothing(self):
        before = self.remote_head()
        self.advance_main(attributes=False)
        with patch.dict(os.environ, {"FACTORY_GH_TOKEN": "tok-invented"}), \
                patch.object(rcf, "token_login", return_value=F.LOGIN), \
                patch.object(rcf, "forge_remote_problem", return_value=(None, None)):
            found = self.refresh([self.pr(isDraft=False)], login="owner")
        self.assertIn("acts as owner", found["errors"][0])
        self.assertEqual((found["labelled"], found["refreshed"]), ([], []))
        self.assert_untouched(before)

    def test_a_comment_that_cannot_be_posted_is_an_error_after_the_label(self):
        self.advance_main(attributes=False)
        found = self.refresh(fail={"comment.upsert"})
        self.assertEqual(found["labelled"], [URL])
        self.assertIn("labelled, but the comment could not be posted", found["errors"][0])

    def test_a_refused_push_is_an_error_and_not_a_refresh(self):
        before = self.remote_head()
        self.advance_main()
        hook = self.root / "origin.git" / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        found = self.refresh([self.pr(isDraft=False)])
        self.assertEqual((found["refreshed"], found["drafted"], self.remote_head()), ([], [URL], before))
        self.assertEqual(len(found["errors"]), 1)
        self.assertIn("put back to draft", found["errors"][0])
        self.assertEqual(self.gh("pr", "view"), [])  # nothing was pushed, so nothing is waited for

    def test_a_merge_queue_takes_a_clean_pr_and_a_conflicting_one_is_still_labelled(self):
        before = self.remote_head()
        self.advance_main()
        found = self.refresh(rules=QUEUE)
        self.assertEqual((found["queued"], found["refreshed"]), ([URL], []))
        self.assert_untouched(before)
        self.advance_main({"docs/notes.md": "other\n", ".gitattributes": ""})
        self.assertEqual(self.refresh(rules=QUEUE)["labelled"], [URL])
        self.assertEqual(self.refresh([self.pr(mergeable="CONFLICTING")], rules=QUEUE)["labelled"], [URL])

    def test_a_pr_that_github_calls_conflicting_but_git_merges_is_pushed_past_the_queue(self):
        """Issue #402: GitHub ignores the target's merge drivers, so the queue cannot take the PR."""
        self.advance_main()
        target = self.origin("rev-parse", "refs/heads/main")
        for changes in ({"mergeable": "CONFLICTING"}, {"mergeStateStatus": "DIRTY"}):
            with self.subTest(changes=changes):
                before = self.remote_head()
                self.assertEqual(self.refresh([self.pr(**changes)], rules=QUEUE, apply=False)["candidates"], [URL])
                self.assertEqual(self.remote_head(), before)
                found = self.refresh([self.pr(**changes)], rules=QUEUE)
                self.assertEqual((found["refreshed"], found["queued"], found["errors"]), ([URL], [], []))
                self.assertEqual(self.origin("rev-parse", self.BRANCH + "^2"), target)
                self.origin("update-ref", "refs/heads/" + self.BRANCH, before)

    def test_a_queue_skips_a_pr_whose_mergeability_github_has_not_given(self):
        before = self.remote_head()
        self.advance_main()
        for changes, reason in (({"mergeable": "UNKNOWN"}, "mergeable-unknown"),
                                ({"mergeStateStatus": "UNKNOWN"}, "mergeable-unknown"),
                                ({"mergeable": None}, "unreadable-mergeable")):
            with self.subTest(changes=changes):
                found = self.refresh([self.pr(**changes)], rules=QUEUE)
                self.assertEqual((found["skipped"], found["queued"], found["refreshed"]),
                                 ([{"pr": URL, "reason": reason}], [], []))
                self.assert_untouched(before)
        self.assertEqual(self.refresh([self.pr(mergeable="UNKNOWN")])["refreshed"], [URL])  # no queue: not read

    def test_gh_is_told_the_repository_that_the_typed_calls_use(self):
        self.advance_main()
        self.refresh(rules=QUEUE)
        listed, rules = self.gh("pr", "list")[0], self.gh("api")[0]
        self.assertEqual(listed[listed.index("--repo") + 1], "example.invalid/owner/project")
        self.assertEqual(rules[2:5], ["repos/owner/project/rules/branches/main", "--hostname", "example.invalid"])

    def test_unreadable_branch_rules_refresh_and_say_so(self):
        self.advance_main()
        found = self.refresh(rules=None)
        self.assertEqual(found["refreshed"], [URL])
        self.assertIn("rules of main could not be read", found["errors"][0])

    def test_a_branch_that_moved_an_unreadable_list_or_no_identity_pushes_nothing(self):
        before = self.remote_head()
        self.advance_main()
        self.assertIn("changed while it was checked", self.refresh([self.pr(headRefOid="0" * 40)])["errors"][0])
        self.assertIn("could not be listed", self.refresh(codes={"pr list": [1]})["errors"][0])
        with patch.dict(os.environ, {"FACTORY_SIGNING_CONFIG": str(self.root / "missing.json")}):
            self.assertEqual(len(self.refresh()["errors"]), 1)
        self.assert_untouched(before)

    def test_a_missing_label_is_created_and_without_a_label_there_is_no_comment(self):
        self.advance_main(attributes=False)
        found = self.refresh(codes={"pr edit": [1]})
        self.assertEqual((found["labelled"], len(self.comments())), ([URL], 1))
        created = self.gh("label", "create")
        self.assertEqual(len(created), 1)
        self.assertNotIn("--force", created[0])
        self.assertEqual(created[0][created[0].index("--repo") + 1], "example.invalid/owner/project")
        found = self.refresh(codes={"pr edit": [1, 1]})
        self.assertEqual((found["labelled"], self.comments()), ([], []))
        self.assertIn("could not be added", found["errors"][0])

    def test_a_pr_whose_checks_may_not_fit_the_time_left_is_deferred(self):
        before = self.remote_head()
        self.advance_main()
        found = self.refresh(deadline=refresh.time.monotonic() + refresh.REFRESH_PR_SECONDS)
        self.assertEqual((found["deferred"], found["refreshed"], found["errors"]), ([URL], [], []))
        self.assert_untouched(before)

    def test_the_gates_own_merge_takes_the_targets_attributes(self):
        """The run's own merge and the scope check use the target's .gitattributes, also on an older branch."""
        self.git("switch", "-q", self.BRANCH)
        self.gates = rcf.Gates(self.repo, self.root / "artifacts", "run1", T.MemoryState())
        self.start()
        self.advance_main()
        merged = self.gates.sync()
        self.assertEqual((merged["status"], merged["conflicts"]), ("MERGED", []))
        self.assertEqual((self.repo / "docs/notes.md").read_text(), "a\nbranch line\nmain line\n")
        self.assertNotIn("docs/notes.md", self.gates.own_files(self.gates.target()[1]))
        (self.repo / ".gitattributes").unlink()  # without --attr-source, git would read the checkout's copy only
        self.assertNotIn("docs/notes.md", self.gates.own_files(self.gates.target()[1]))

    def test_preflight_merges_into_no_pr_even_with_refresh_prs(self):
        self.write(".archon/radio-cps-factory.json", json.dumps(T.policy(publication="pull-request", refresh_prs=True)))
        self.git("commit", "-qam", "opt in")
        self.git("push", "-q", "origin", "HEAD:main")
        before = self.remote_head()
        gates = rcf.Gates(self.repo, self.root / "artifacts", "run1", T.MemoryState())
        cli = [T.PY, "-c", "print('Archon CLI v0.20.2')"]
        with self.fake([]), patch.dict(os.environ, {"ARCHON_CLI_COMMAND": json.dumps(cli)}), \
                patch.object(rcf, "execute", F.Forge(rcf.execute)):
            gates.preflight({})
        self.assertEqual([a for a in self.gh("pr", "list") if "--draft" not in a], [])
        self.assertEqual([a for a in self.calls if a[0] == "git" and "push" in a], [])
        self.assertEqual(self.remote_head(), before)
        with self.assertRaisesRegex(ValueError, "refresh_prs must be true or false"):
            rcf.validate_policy(T.policy(refresh_prs="yes"))


class RefreshActionTests(RefreshRepo):
    def action(self, prs):
        artifacts = self.root / "artifacts"
        with self.fake(prs), patch.dict(os.environ, {"ARTIFACTS_DIR": str(artifacts)}), \
                patch.object(refresh.Path, "cwd", return_value=self.repo):
            return refresh.run_action("refresh_run", {}), artifacts / "refresh.json"

    def test_only_the_targets_policy_opts_a_project_in(self):
        self.write(".archon/radio-cps-factory.json", json.dumps(checked_policy(refresh_prs=True)))  # not on the target
        self.advance_main({"docs/other.md": "x\n"})
        before = self.remote_head()
        result, _ = self.action([self.pr()])
        self.assertEqual((result["opted_in"], result["refreshed"], self.gh()), (False, 0, []))
        self.assertEqual(self.remote_head(), before)
        self.advance_main({".archon/radio-cps-factory.json": json.dumps(checked_policy(refresh_prs=True))})
        result, record = self.action([self.pr()])
        self.assertEqual((result["opted_in"], result["refreshed"], result["errors"]), (True, 1, 0))
        declared = (ROOT / "packs" / "radio-cps-refresh" / "rcf-refresh" / "rcf-refresh.yaml").read_text(encoding="utf-8")
        self.assertEqual(set(result) - {"metrics"}, set(declared.split("required: [", 1)[1].split("]", 1)[0].split(", ")))
        self.assertEqual(json.loads(record.read_text())["refreshed"], [URL])

    def descriptor_text(self):
        argv = ["python3", "-c", "pass"]
        return json.dumps({"schema_version": 1, "profile": "product", "refresh_prs": True, "publication": "pull-request",
                           "checks": [{"id": "unit", "argv": argv, "timeout_seconds": 60}], "qa_allowed_executables": ["python3"]})

    def test_a_descriptor_on_the_target_opts_in_through_its_profile(self):
        self.advance_main({"docs/other.md": "x\n"})  # clones the origin as `other`
        (self.root / "other" / ".archon" / "radio-cps-factory.json").unlink()
        self.advance_main({".archon/factory.json": self.descriptor_text()})
        result, _ = self.action([self.pr()])
        self.assertEqual((result["opted_in"], result["refreshed"], result["errors"]), (True, 1, 0))

    def test_a_target_with_both_policy_files_is_not_refreshed(self):
        self.advance_main({".archon/factory.json": self.descriptor_text()})
        with self.assertRaisesRegex(ValueError, "policy_two_sources"):
            self.action([self.pr()])

    def test_an_error_fails_the_run_after_the_record_is_written(self):
        self.advance_main({".archon/radio-cps-factory.json": json.dumps(checked_policy(refresh_prs=True))})
        with self.assertRaisesRegex(ValueError, "changed while it was checked"):
            self.action([self.pr(headRefOid="0" * 40)])
        self.assertTrue(json.loads((self.root / "artifacts" / "refresh.json").read_text())["errors"])


class AnalysisRefreshTests(RefreshRepo):
    BRANCH = "archon/task-rcf-analyze-7"
    COVERAGE = ("import os, pathlib\nassert os.path.isdir(os.environ['RCF_TEST_DATA'])\n"
                "print(pathlib.Path('coverage.json').read_text() if pathlib.Path('coverage.json').exists() "
                "else '{\"covered\": 1, \"total\": 2}')")
    POLICY = checked_policy(analyze={"data_env": "RCF_TEST_DATA",
                                     "rea_image": "ghcr.io/example/rea@sha256:" + "0" * 64,
                                     "max_hypotheses": 5, "docs_paths": ["docs/**"], "test_paths": ["tests/**"],
                                     "notes_path": "docs/notes.md",
                                     "checks": [{"id": "facts", "argv": [T.PY, "-c", "pass"], "timeout_seconds": 60}],
                                     "coverage": {"argv": [T.PY, "-c", COVERAGE], "timeout_seconds": 60}})

    def setUp(self):
        super().setUp()
        data = self.root / "data"
        data.mkdir()
        env = patch.dict(os.environ, {"RCF_TEST_DATA": str(data)})
        env.start()
        self.addCleanup(env.stop)

    def test_an_analysis_pr_runs_the_analyze_checks_and_coverage(self):
        self.advance_main()
        found = self.refresh([self.pr(isDraft=False)])
        self.assertEqual((found["refreshed"], found["errors"]), ([URL], []))
        self.assertEqual(self.forge.writes(), [])  # nothing would mark an analysis PR ready again
        self.assertEqual(sorted(p.name for p in (self.logs / "7").iterdir()), ["coverage.log", "facts.log"])
        before = self.remote_head()
        self.advance_main({"coverage.json": "not a count"})
        found = self.refresh()
        self.assertEqual(found["check_failures"], [{"pr": URL, "checks": ["coverage"]}])
        self.assertEqual(self.remote_head(), before)

    def test_without_the_data_folder_nothing_is_pushed_or_labelled(self):
        before = self.remote_head()
        self.advance_main()
        with patch.dict(os.environ, {"RCF_TEST_DATA": ""}):
            found = self.refresh()
        self.assertIn("RCF_TEST_DATA", found["errors"][0])
        self.assert_untouched(before)


class CommentTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"RCF_TEST_DENY": "SecretVendorTool"})
        env.start()
        self.addCleanup(env.stop)
        self.policy = {"deny_list_env": ["RCF_TEST_DENY"]}

    def comment(self, *items):
        return refresh.conflict_comment("main", "conflict", list(items), self.policy)

    def test_a_path_the_leak_filter_flags_is_withheld_and_never_shown_in_part(self):
        body = self.comment("src/a.py", "notes/SecretVendorTool.md")
        self.assertIn("src/a.py", body)
        self.assertNotIn("SecretVendorTool", body)
        self.assertNotIn("notes/", body)
        self.assertIn("1 more withheld by the leak filter (reasons: deny_term)", body)

    def test_a_name_cannot_leave_the_code_block(self):
        self.assertNotIn("\n@someone", self.comment("a\n@someone"))

    def test_without_a_working_leak_filter_no_name_is_posted(self):
        self.policy = {"deny_list_env": ["RCF_TEST_UNSET"]}
        self.assertNotIn("src/a.py", self.comment("src/a.py"))


class RefreshContractTests(RefreshRepo):
    """No step of the refresh rebases, forces or signs with a key other than the automation identity's."""

    def test_no_command_rebases_forces_or_uses_another_key(self):
        commands = []
        self.advance_main()
        self.refresh([self.pr(isDraft=False)])
        commands += self.calls
        self.advance_main({"FAIL": "x\n"})
        self.refresh()
        commands += self.calls
        self.advance_main({"docs/notes.md": "other\n", ".gitattributes": ""})
        self.refresh(codes={"pr edit": [1]})
        commands += self.calls
        key = "user.signingkey=" + str(self.keys / "automation")
        signing = [a for a in commands if "commit-tree" in a or "commit" in a]
        self.assertTrue(signing)
        for argv in commands:
            with self.subTest(argv=argv):
                words = set(argv)
                if argv[0] != "ssh-keygen":  # there -f names a file
                    self.assertFalse(words & {"rebase", "--force", "-f", "--force-with-lease", "--force-if-includes",
                                              "--mirror"})
                self.assertEqual([a for a in argv if a.startswith("user.signingkey=") and a != key], [])
                if argv in signing:
                    self.assertIn(key, argv)
                if "push" in argv:
                    refspec = argv[-1]
                    self.assertFalse(refspec.startswith("+"))
                    self.assertTrue(refspec.endswith(":refs/heads/" + self.BRANCH), refspec)


class RefreshMetricsTests(unittest.TestCase):
    FOUND = {"opted_in": True, "locked": False, "refreshed": ["a", "b"], "labelled": ["c"], "deferred": []}

    def test_a_refresh_that_ran_records_its_counts(self):
        records = {r["name"]: r["value"] for r in refresh.refresh_metrics(self.FOUND)}
        self.assertEqual(records, {"rcf.refresh_runs": 1, "rcf.refresh_prs_refreshed": 2, "rcf.refresh_prs_labelled": 1,
                                   "rcf.refresh_prs_deferred": 0})

    def test_a_project_that_has_not_opted_in_or_a_held_lock_records_nothing(self):
        self.assertEqual(refresh.refresh_metrics({**self.FOUND, "opted_in": False}), [])
        self.assertEqual(refresh.refresh_metrics({**self.FOUND, "locked": True}), [])


if __name__ == "__main__":
    unittest.main()
