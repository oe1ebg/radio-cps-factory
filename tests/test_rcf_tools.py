"""rcf_sweep removes only run worktrees, after it saves their work; rcf_release only moves its own symlink; rcf_ready
marks only green factory drafts ready; rcf_refresh merges the target into a factory PR that it left behind."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import forgefake as F  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

STUB = r"""
import json, os, sys
from pathlib import Path
home = Path(os.environ["ARCHON_HOME"])
args = sys.argv[1:]
with open(home / "calls.log", "a") as log:
    log.write(" ".join(args) + "\n")
if args[:2] == ["isolation", "list"] and (home / "isolation.txt").exists():
    sys.stdout.write((home / "isolation.txt").read_text())
elif args[:2] == ["workflow", "runs"] and (home / "runs.json").exists():
    data = json.loads((home / "runs.json").read_text())
    runs = [r for r in data["runs"] if r["status"] == args[args.index("--status") + 1]]
    print(json.dumps({"runs": runs, "total": len(runs) + data.get("hidden", 0)}))
else:
    sys.exit(1)
"""


def run(*args, cwd=None, env=None, check=True):
    return subprocess.run(list(args), cwd=cwd, env=env, capture_output=True, text=True, check=check)


class SweepTests(unittest.TestCase):
    """The archon command is a stub: it answers from files in a fake ARCHON_HOME and logs every call."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rcf-sweep-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "archon-home"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (self.root / "stub.py").write_text(STUB)
        (bin_dir / "archon").write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, self.root / "stub.py"))
        (bin_dir / "archon").chmod(0o755)
        self.env = {**os.environ, "ARCHON_HOME": str(self.home),
                    "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]}
        self.repo = self.make_repo("project")
        self.other = self.make_repo("other")
        (self.repo / ".gitignore").write_text("*.secret\nbuild/\n")
        run("git", "add", ".gitignore", cwd=self.repo)
        run("git", "commit", "-qm", "ignore rules", cwd=self.repo)
        runs = self.home / "workspaces" / "invented" / "project" / "worktrees"
        self.done = self.add_worktree(self.repo, runs / "task-done", "task-done")
        (self.done / "new.txt").write_text("unpushed\n")
        run("git", "add", "new.txt", cwd=self.done)
        run("git", "commit", "-qm", "unpushed work", cwd=self.done)
        (self.done / "a.txt").write_text("dirty\n")
        (self.done / "note.txt").write_text("untracked\n")
        (self.done / "local.secret").write_text("ignored\n")
        (self.done / "build").mkdir()
        (self.done / "build" / "out.bin").write_bytes(b"\x00\xff")
        self.live = self.add_worktree(self.repo, runs / "task-live", "task-live")
        self.hand = self.add_worktree(self.repo, self.root / "wt-hand", "hand")
        (self.hand / "mine.txt").write_text("by hand\n")
        self.elsewhere = self.add_worktree(self.other, self.home / "workspaces" / "invented" / "other" / "task-x", "x")
        self.set_isolation(self.done, self.live, self.elsewhere)
        self.set_runs((self.done, "completed"), (self.live, "paused"))

    def make_repo(self, name):
        repo = self.root / name
        repo.mkdir()
        for args in (("init", "-q", "-b", "main"), ("config", "user.name", "t"), ("config", "user.email", "t@localhost"),
                     ("config", "commit.gpgsign", "false")):
            run("git", *args, cwd=repo)
        (repo / "a.txt").write_text("a\n")
        run("git", "add", "a.txt", cwd=repo)
        run("git", "commit", "-qm", "init", cwd=repo)
        return repo

    def add_worktree(self, repo, path, branch):
        path.parent.mkdir(parents=True, exist_ok=True)
        run("git", "worktree", "add", "-q", "-b", branch, str(path), cwd=repo)
        return path

    def set_isolation(self, *paths):
        lines = ["invented-remote:"]
        for path in paths:
            lines += ["  " + path.name, "    Path: " + str(path), "    Type: task | Platform: cli | Last activity: 0d ago"]
        text = "\n".join(lines) + "\n\nTotal: %d worktree environment(s)\n" % len(paths)
        (self.home / "isolation.txt").write_text(text)

    def set_runs(self, *runs, hidden=0):
        (self.home / "runs.json").write_text(json.dumps(
            {"runs": [{"working_path": str(path), "status": status} for path, status in runs], "hidden": hidden}))

    def sweep(self, *extra, check=True):
        return run(sys.executable, str(ROOT / "tools/rcf_sweep.py"), str(self.repo), *extra, env=self.env, check=check)

    def salvage(self):
        return next((self.home / "factory" / "salvage").iterdir())

    def archived(self, pattern):
        return sorted(run("tar", "tzf", str(next(self.salvage().glob(pattern)))).stdout.split())

    def assert_nothing_removed(self):
        for path in (self.done, self.live, self.hand, self.elsewhere):
            self.assertTrue(path.exists(), path.name)
        self.assertEqual((self.done / "local.secret").read_text(), "ignored\n")
        self.assertFalse((self.home / "factory").exists())

    def test_dry_run_changes_nothing(self):
        out = self.sweep().stdout
        self.assertRegex(out, r"would remove %s \(\d+ unpushed commits, uncommitted changes, ignored files\)"
                         % re.escape(str(self.done)))
        self.assertIn("keep (live run) %s" % self.live, out)
        self.assertIn("keep (not a run worktree) %s" % self.hand, out)
        self.assertNotIn(str(self.elsewhere), out)
        self.assert_nothing_removed()

    def test_apply_removes_only_the_run_worktree_that_is_not_live(self):
        self.sweep("--apply")
        self.assertFalse(self.done.exists())
        self.assertTrue(self.live.exists())
        self.assertTrue(self.elsewhere.exists())
        self.assertEqual((self.hand / "mine.txt").read_text(), "by hand\n")
        listed = run("git", "worktree", "list", "--porcelain", cwd=self.repo).stdout
        self.assertNotIn(str(self.done), listed)
        self.assertIn(str(self.hand), listed)
        self.assertIn(str(self.live), listed)

    def test_apply_salvages_commits_changes_and_untracked_files(self):
        self.sweep("--apply")
        salvage = self.salvage()
        heads = run("git", "bundle", "list-heads", str(salvage / "unpushed.bundle"), cwd=self.repo).stdout
        self.assertIn(run("git", "rev-parse", "task-done", cwd=self.repo).stdout.strip(), heads)
        self.assertIn("dirty", next(salvage.glob("*.diff")).read_text())
        self.assertEqual(self.archived("*.untracked.tgz"), ["note.txt"])

    def test_apply_salvages_ignored_files(self):
        self.sweep("--apply")
        self.assertEqual(self.archived("*.ignored.tgz"), ["build/out.bin", "local.secret"])
        out = self.root / "restored"
        out.mkdir()
        run("tar", "xzf", str(next(self.salvage().glob("*.ignored.tgz"))), cwd=out)
        self.assertEqual((out / "local.secret").read_text(), "ignored\n")
        self.assertEqual((out / "build" / "out.bin").read_bytes(), b"\x00\xff")

    def test_ignored_files_are_salvaged_from_a_worktree_with_no_other_work(self):
        run("git", "reset", "-q", "--hard", "main", cwd=self.done)
        (self.done / "note.txt").unlink()
        self.assertRegex(self.sweep().stdout, r"\(\d+ unpushed commits, ignored files\)")
        self.sweep("--apply")
        self.assertFalse(self.done.exists())
        self.assertEqual(self.archived("*.ignored.tgz"), ["build/out.bin", "local.secret"])

    def test_worktree_under_workspaces_that_archon_does_not_list_is_kept(self):
        self.set_isolation(self.live)
        out = self.sweep("--apply").stdout
        self.assertIn("keep (not a run worktree) %s" % self.done, out)
        self.assert_nothing_removed()

    def test_listed_worktree_outside_workspaces_is_kept(self):
        self.set_isolation(self.done, self.live, self.hand)
        out = self.sweep("--apply").stdout
        self.assertIn("keep (not a run worktree) %s" % self.hand, out)
        self.assertTrue(self.hand.exists())
        self.assertFalse(self.done.exists())

    def test_every_live_status_keeps_the_worktree(self):
        for status in ("running", "pending", "paused"):
            self.set_runs((self.done, status), (self.live, status))
            out = self.sweep("--apply").stdout
            self.assertIn("keep (live run) %s" % self.done, out)
            self.assertIn("Removed 0 worktrees", out)
            self.assertTrue(self.done.exists())
            self.assertTrue(self.live.exists())

    def test_locked_worktree_is_kept(self):
        run("git", "worktree", "lock", str(self.done), cwd=self.repo)
        self.assertIn("keep (locked) %s" % self.done, self.sweep("--apply").stdout)
        self.assertTrue(self.done.exists())

    def test_apply_refuses_when_live_runs_are_unknown(self):
        (self.home / "runs.json").unlink()
        result = self.sweep("--apply", check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("Live runs are unknown", result.stderr)
        self.assertIn("Refusing --apply", result.stderr)
        self.assert_nothing_removed()
        dry = self.sweep()
        self.assertIn("Live runs are unknown", dry.stderr)
        self.assertIn("keep (live runs unknown) %s" % self.done, dry.stdout)

    def test_apply_refuses_when_the_list_of_live_runs_is_cut_short(self):
        self.set_runs((self.done, "completed"), (self.live, "paused"), hidden=1)
        self.assertEqual(self.sweep("--apply", check=False).returncode, 2)
        self.assert_nothing_removed()

    def test_apply_refuses_when_the_runs_answer_is_not_readable(self):
        (self.home / "runs.json").write_text('{"runs": "none"}')
        self.assertEqual(self.sweep("--apply", check=False).returncode, 2)
        self.assert_nothing_removed()

    def test_apply_refuses_when_run_worktrees_are_unknown(self):
        (self.home / "isolation.txt").unlink()
        result = self.sweep("--apply", check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("Run worktrees are unknown", result.stderr)
        self.assert_nothing_removed()

    def test_apply_refuses_without_the_archon_command(self):
        self.env["PATH"] = os.pathsep.join([str(Path(shutil.which("git")).parent), "/usr/bin", "/bin"])
        if shutil.which("archon", path=self.env["PATH"]):
            self.skipTest("an archon command sits next to git")
        result = self.sweep("--apply", check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("not on PATH", result.stderr)
        self.assert_nothing_removed()

    def test_only_read_only_archon_commands_are_called(self):
        self.sweep("--apply")
        calls = (self.home / "calls.log").read_text().splitlines()
        self.assertEqual(len(calls), 5)
        for call in calls:
            self.assertRegex(call, r"^(isolation list|workflow runs --all --json --status \w+ --limit \d+)$")


class ReleaseTests(unittest.TestCase):
    def test_dev_and_show_move_only_the_pack_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "ARCHON_HOME": tmp}
            out = run(sys.executable, str(ROOT / "tools/rcf_release.py"), "--dev", env=env).stdout
            link = Path(tmp) / "workflows" / "radio-cps-factory"
            self.assertTrue(link.is_symlink())
            self.assertEqual(Path(os.readlink(link)), ROOT)
            self.assertEqual(Path(os.readlink(Path(tmp) / "workflows" / "radio-cps-refresh")), ROOT / "packs" / "radio-cps-refresh")
            self.assertEqual(run(sys.executable, str(ROOT / "tools/rcf_release.py"), "--show", env=env).stdout.count("->"), 2)
            self.assertIn("radio-cps-factory", out)
            link.unlink()
            link.mkdir()
            refused = run(sys.executable, str(ROOT / "tools/rcf_release.py"), "--dev", env=env, check=False)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("is not a symlink", refused.stderr)

    def test_unsigned_or_missing_tag_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run(sys.executable, str(ROOT / "tools/rcf_release.py"), "no-such-tag-xyz",
                         env={**os.environ, "ARCHON_HOME": tmp}, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((Path(tmp) / "workflows" / "radio-cps-factory").exists())


GH_STUB = r"""
import json, os, sys
from pathlib import Path
home = Path(os.environ["GH_STUB_HOME"])
args = sys.argv[1:]
with open(home / "gh.log", "a") as log:
    log.write(" ".join(args) + "\n")
if args[:2] == ["pr", "list"]:
    sys.stdout.write((home / "prs.json").read_text())
elif args[:2] == ["pr", "view"]:
    views = home / "views.json"
    answer = json.loads(views.read_text()).get(args[2].rsplit("/", 1)[-1]) if views.exists() else None
    if answer is None:
        sys.stderr.write("no view\n")
        sys.exit(1)
    sys.stdout.write(json.dumps(answer))
elif args[:1] == ["api"]:
    sys.stdout.write("[]")  # no rule on the branch
elif args[:2] not in (["pr", "ready"], ["pr", "edit"], ["pr", "comment"]) or (home / "refuse").exists():
    sys.stderr.write("refused\n")
    sys.exit(1)
"""


# The `archon` on PATH: the typed forge calls, logged beside gh's, and a list of live runs that is empty.
ARCHON_STUB = r"""
import json, os, sys
from pathlib import Path
home = Path(os.environ["GH_STUB_HOME"])
args = sys.argv[1:]
if args[:1] != ["forge"]:
    print(json.dumps({"runs": [], "total": 0}))
    sys.exit(0)
op = args[1]
request = json.loads(Path(args[args.index("--data-file") + 1]).read_text())
repo = {"host": "example.invalid", "path": "owner/project"}
value = {}
if op == "resolve":
    value = {"kind": "resolved", "repo": repo}
    if request.get("web"):
        value["subject"] = {"kind": "pr", "number": int(request["remote"].rsplit("/", 1)[1])}
elif op == "actor.self":
    value = {"actor": {"login": "automation-account"}}
else:
    with open(home / "gh.log", "a") as log:
        log.write("forge %s %d\n" % (op, request["ref"]["number"]))
    if (home / "refuse").exists():
        print(json.dumps({"ok": False, "error": {"kind": "forbidden", "message": "refused"}}))
        sys.exit(1)
print(json.dumps({"ok": True, "result": {"op": op, "value": value}}))
"""


def stub_env(root):
    """The environment of a tool that finds the gh and archon stubs, and nothing of this machine's forge setup."""
    bin_dir = root / "bin"
    bin_dir.mkdir()
    for name, code in (("gh", GH_STUB), ("archon", ARCHON_STUB)):
        (bin_dir / name).write_text("#!" + sys.executable + "\n" + code)
        (bin_dir / name).chmod(0o755)
    return F.forge_free({**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "GH_STUB_HOME": str(root)},
                        root / "archon-home")


class ReadyTests(unittest.TestCase):
    """Issue #169. gh and archon are stubs on PATH: gh lists PRs from a file; both log what they are asked."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rcf-ready-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.env = stub_env(self.root)
        self.project = self.root / "project"
        (self.project / ".archon").mkdir(parents=True)
        for command in (["init", "-q"], ["remote", "add", "origin", "https://example.invalid/owner/project.git"]):
            run("git", "-C", str(self.project), *command, env=self.env)
        self.policy({"publication": "pull-request", "target_branch": "trunk"})
        prs = [{"number": n, "url": "https://example.invalid/pull/%d" % n, "isDraft": True, "isCrossRepository": False,
                "headRefName": head, "baseRefName": "trunk"}
               for n, head in ((2, "archon/task-rcf-deliver-2"), (3, "feature/mine"), (4, "archon/task-rcf-deliver-4"),
                               (5, "archon/task-rcf-deliver-5"))]
        (self.root / "prs.json").write_text(json.dumps(prs))
        ok = {"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS"}
        views = {str(n): {"number": n, "url": "https://example.invalid/pull/%d" % n, "headRefName": "archon/task-rcf-deliver-%d" % n,
                          "headRefOid": "a" * 40, "baseRefName": "trunk", "isDraft": True, "isCrossRepository": False,
                          "mergeable": "MERGEABLE", "mergeStateStatus": "DRAFT", "statusCheckRollup": [ok], "labels": []}
                 for n in (2, 3, 4, 5)}
        views["4"]["statusCheckRollup"] = [{**ok, "status": "IN_PROGRESS", "conclusion": ""}]  # checks still running
        views["5"]["statusCheckRollup"] = [{**ok, "conclusion": "FAILURE"}]
        (self.root / "views.json").write_text(json.dumps(views))

    def policy(self, value):
        (self.project / ".archon" / "radio-cps-factory.json").write_text(json.dumps(value))

    def ready(self, *extra, check=True):
        return run(sys.executable, str(ROOT / "tools/rcf_ready.py"), str(self.project), *extra, env=self.env, check=check)

    def calls(self):
        log = self.root / "gh.log"
        return log.read_text().splitlines() if log.exists() else []

    def test_a_dry_run_lists_and_apply_marks_only_the_green_factory_draft(self):
        self.assertEqual(self.ready().stdout, "would mark ready: https://example.invalid/pull/2\n"
                         "stays a draft: https://example.invalid/pull/4 (pending: checks-pending; unit)\n"
                         "stays a draft: https://example.invalid/pull/5 (red: checks-failed; unit)\n")
        self.assertFalse([c for c in self.calls() if c.startswith("forge ")])
        self.assertIn("--base trunk", self.calls()[0])
        self.assertTrue(self.ready("--apply").stdout.startswith("ready: https://example.invalid/pull/2\n"))
        self.assertEqual([c for c in self.calls() if c.startswith("forge ")], ["forge pr.ready 2"])

    def test_a_project_without_ci_marks_its_drafts_ready_without_looking_at_checks(self):
        self.policy({"publication": "pull-request", "target_branch": "trunk", "ci_checks": False})
        self.assertEqual(self.ready("--apply").stdout, "ready: https://example.invalid/pull/2\n"
                         "ready: https://example.invalid/pull/4\nready: https://example.invalid/pull/5\n")

    def test_a_refused_ready_exits_with_one_and_a_push_project_calls_no_gh(self):
        (self.root / "refuse").write_text("")
        failed = self.ready("--apply", check=False)
        self.assertEqual(failed.returncode, 1)
        self.assertNotIn("ready: ", failed.stdout.replace("stays a draft", ""))
        self.assertIn("PR #2 could not be marked ready: forge pr.ready failed: forbidden: refused", failed.stderr)
        (self.root / "gh.log").unlink()
        self.policy({"publication": "push"})
        self.assertIn("nothing to do", self.ready("--apply").stdout)
        self.assertEqual(self.calls(), [])

    def test_in_app_mode_without_the_app_key_nothing_is_called(self):
        run("git", "-C", str(self.project), "remote", "set-url", "origin", "https://github.com/owner/project.git", env=self.env)
        self.env.update({"GITHUB_APP_ID": "123", "GITHUB_APP_PRIVATE_KEY_PATH": str(self.root / "missing.pem")})
        failed = self.ready("--apply", check=False)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("Signing the App's JWT failed", failed.stderr)
        self.assertEqual(self.calls(), [])


class RefreshTests(unittest.TestCase):
    """Issue #173. A real remote and project checkout; gh is the stub of ReadyTests and lists one factory PR."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rcf-refresh-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        env = stub_env(self.root)
        self.origin, self.project = self.root / "origin.git", self.root / "project"
        run("git", "init", "-q", "--bare", "-b", "main", str(self.origin))
        run("git", "clone", "-q", str(self.origin), str(self.project))
        (self.project / ".archon").mkdir()
        # Fails when the merged tree holds the file FAIL.
        check = [sys.executable, "-c", "import pathlib, sys; sys.exit(pathlib.Path('FAIL').exists())"]
        (self.project / ".archon" / "radio-cps-factory.json").write_text(json.dumps({
            "schema_version": 1, "checks": [{"id": "unit", "argv": check, "timeout_seconds": 60}],
            "qa_allowed_executables": [sys.executable], "allow_device_access": sys.platform != "darwin",
            "ci_wait_seconds": 0}))  # the refresh reads a PR it put back to draft once, and never waits
        key = self.root / "automation"
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key))
        (self.project / "notes.md").write_text("a\n")
        self.commit("base")
        self.git("push", "-q", "origin", "HEAD:main")
        self.git("switch", "-q", "-c", "archon/task-rcf-deliver-9")
        (self.project / "notes.md").write_text("a\nbranch line\n")
        self.git("add", "-A")
        self.git("-c", "user.name=Automation", "-c", "user.email=auto@localhost", "-c", "gpg.format=ssh",
                 "-c", "user.signingkey=" + str(key), "commit", "-q", "-S", "-m", "branch")
        self.git("push", "-q", "origin", "HEAD:archon/task-rcf-deliver-9")
        self.git("switch", "-q", "main")
        (self.project / ".gitattributes").write_text("notes.md merge=union\n")
        (self.project / "notes.md").write_text("a\nmain line\n")
        self.commit("main")
        self.git("push", "-q", "origin", "HEAD:main")
        self.head = self.remote("archon/task-rcf-deliver-9")
        (self.root / "prs.json").write_text(json.dumps([{
            "number": 9, "url": "https://example.invalid/pull/9", "headRefName": "archon/task-rcf-deliver-9",
            "headRefOid": self.head, "isCrossRepository": False}]))
        (self.root / "allowed").write_text("auto@localhost " + key.with_suffix(".pub").read_text())
        identity = self.root / "identity.json"
        identity.write_text(json.dumps({"name": "Automation", "email": "auto@localhost", "private_key": str(key),
                                        "public_key": str(key.with_suffix(".pub")), "allowed_signers": str(self.root / "allowed")}))
        self.env = {**env, "FACTORY_SIGNING_CONFIG": str(identity), "ARCHON_HOME": str(self.root / "archon-home")}

    def git(self, *args):
        return run("git", *args, cwd=self.project).stdout.strip()

    def commit(self, message):
        self.git("add", "-A")
        self.git("-c", "user.name=O", "-c", "user.email=o@localhost", "-c", "commit.gpgsign=false", "commit", "-qm", message)

    def remote(self, branch):
        return run("git", "rev-parse", "refs/heads/" + branch, cwd=self.origin).stdout.strip()

    def refresh(self, *extra):
        return run(sys.executable, str(ROOT / "tools/rcf_refresh.py"), str(self.project), *extra, env=self.env)

    def test_a_dry_run_lists_and_apply_merges_signs_and_pushes(self):
        self.assertEqual(self.refresh().stdout, "would merge main into: https://example.invalid/pull/9\n")
        self.assertEqual(self.remote("archon/task-rcf-deliver-9"), self.head)
        self.assertEqual(self.refresh("--apply").stdout, "merged main into: https://example.invalid/pull/9\n")
        new = self.remote("archon/task-rcf-deliver-9")
        self.assertEqual(run("git", "log", "-1", "--format=%P", new, cwd=self.origin).stdout.split(),
                         [self.head, self.remote("main")])
        self.assertEqual(run("git", "show", new + ":notes.md", cwd=self.origin).stdout, "a\nbranch line\nmain line\n")

    def test_a_ready_pr_goes_back_to_draft_before_the_push(self):
        prs = json.loads((self.root / "prs.json").read_text())
        prs[0]["isDraft"] = False
        (self.root / "prs.json").write_text(json.dumps(prs))
        self.assertEqual(self.refresh("--apply").stdout, "merged main into: https://example.invalid/pull/9\n"
                         "put back to draft before the push: https://example.invalid/pull/9\n"
                         "stays a draft (UNREADABLE: unreadable): https://example.invalid/pull/9\n")
        self.assertIn("forge pr.draft 9\n", (self.root / "gh.log").read_text())

    def test_a_failed_check_is_reported_and_an_error_exits_with_1(self):
        (self.project / "FAIL").write_text("x\n")
        self.commit("main breaks")
        self.git("push", "-q", "origin", "HEAD:main")
        result = self.refresh("--apply")
        self.assertIn("checks failed, labelled factory:conflict: https://example.invalid/pull/9 (unit)", result.stdout)
        self.assertEqual(self.remote("archon/task-rcf-deliver-9"), self.head)
        self.env["FACTORY_SIGNING_CONFIG"] = str(self.root / "missing.json")
        failed = run(sys.executable, str(ROOT / "tools/rcf_refresh.py"), str(self.project), env=self.env, check=False)
        self.assertEqual(failed.returncode, 1)

    def test_in_app_mode_without_the_app_key_nothing_is_pushed_or_called(self):
        run("git", "-C", str(self.project), "remote", "set-url", "origin", "https://github.com/owner/project.git", env=self.env)
        self.env.update({"GITHUB_APP_ID": "123", "GITHUB_APP_PRIVATE_KEY_PATH": str(self.root / "missing.pem")})
        failed = run(sys.executable, str(ROOT / "tools/rcf_refresh.py"), str(self.project), "--apply", env=self.env, check=False)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("Signing the App's JWT failed", failed.stderr)
        self.assertFalse((self.root / "gh.log").exists())
        self.assertEqual(self.remote("archon/task-rcf-deliver-9"), self.head)


if __name__ == "__main__":
    unittest.main()
