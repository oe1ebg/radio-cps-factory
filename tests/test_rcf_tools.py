"""rcf_sweep salvages before it removes and stays inside one project; rcf_release only moves its own symlink."""
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def run(*args, cwd=None, env=None, check=True):
    return subprocess.run(list(args), cwd=cwd, env=env, capture_output=True, text=True, check=check)


class SweepTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rcf-sweep-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "archon-home"
        self.home.mkdir()
        self.env = {**os.environ, "ARCHON_HOME": str(self.home)}
        self.repo = self.make_repo("project")
        self.other = self.make_repo("other")
        run("git", "worktree", "add", "-q", "-b", "done", str(self.root / "wt-done"), cwd=self.repo)
        (self.root / "wt-done" / "new.txt").write_text("unpushed\n")
        run("git", "add", "new.txt", cwd=self.root / "wt-done")
        run("git", "commit", "-qm", "unpushed work", cwd=self.root / "wt-done")
        (self.root / "wt-done" / "a.txt").write_text("dirty\n")
        run("git", "worktree", "add", "-q", "-b", "live", str(self.root / "wt-live"), cwd=self.repo)
        run("git", "worktree", "add", "-q", "-b", "elsewhere", str(self.root / "wt-other"), cwd=self.other)
        with sqlite3.connect(self.home / "archon.db") as conn:
            conn.execute("create table remote_agent_workflow_runs (working_path text, status text)")
            conn.execute("insert into remote_agent_workflow_runs values (?, 'paused')", (str(self.root / "wt-live"),))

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

    def sweep(self, *extra):
        return run(sys.executable, str(ROOT / "tools/rcf_sweep.py"), str(self.repo), *extra, env=self.env)

    def test_dry_run_changes_nothing(self):
        out = self.sweep().stdout
        self.assertIn("would remove", out)
        self.assertIn("keep (live run)", out)
        self.assertTrue((self.root / "wt-done").exists())

    def test_apply_salvages_then_removes_only_finished_worktrees_of_this_project(self):
        self.sweep("--apply")
        self.assertFalse((self.root / "wt-done").exists())
        self.assertTrue((self.root / "wt-live").exists())
        self.assertTrue((self.root / "wt-other").exists())
        salvage = next((self.home / "factory" / "salvage").iterdir())
        self.assertTrue((salvage / "unpushed.bundle").exists())
        self.assertIn("dirty", next(salvage.glob("*.diff")).read_text())
        heads = run("git", "bundle", "list-heads", str(salvage / "unpushed.bundle"), cwd=self.repo).stdout
        branch_head = run("git", "rev-parse", "done", cwd=self.repo).stdout.strip()
        self.assertIn(branch_head, heads)


class ReleaseTests(unittest.TestCase):
    def test_dev_and_show_move_only_the_pack_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "ARCHON_HOME": tmp}
            out = run(sys.executable, str(ROOT / "tools/rcf_release.py"), "--dev", env=env).stdout
            link = Path(tmp) / "workflows" / "radio-cps-factory"
            self.assertTrue(link.is_symlink())
            self.assertEqual(Path(os.readlink(link)), ROOT / ".archon/workflows/radio-cps-factory")
            self.assertIn("->", run(sys.executable, str(ROOT / "tools/rcf_release.py"), "--show", env=env).stdout)
            self.assertIn("radio-cps-factory", out)

    def test_unsigned_or_missing_tag_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run(sys.executable, str(ROOT / "tools/rcf_release.py"), "no-such-tag-xyz",
                         env={**os.environ, "ARCHON_HOME": tmp}, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((Path(tmp) / "workflows" / "radio-cps-factory").exists())


if __name__ == "__main__":
    unittest.main()
