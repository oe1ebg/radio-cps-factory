"""rcf_sweep keeps a failed run, saves binary changes and never overwrites an earlier salvage file."""
from pathlib import Path
import unittest

import test_rcf_tools as base


class SweepFixes(unittest.TestCase):
    setUp = base.SweepTests.setUp
    make_repo = base.SweepTests.make_repo
    add_worktree = base.SweepTests.add_worktree
    set_isolation = base.SweepTests.set_isolation
    set_runs = base.SweepTests.set_runs
    sweep = base.SweepTests.sweep
    salvage = base.SweepTests.salvage
    archived = base.SweepTests.archived

    def test_failed_run_keeps_its_worktree(self):
        self.set_runs((self.done, "failed"), (self.live, "paused"))
        out = self.sweep("--apply").stdout
        self.assertIn("keep (live run) %s" % self.done, out)
        self.assertTrue(self.done.exists())
        self.assertFalse((self.home / "factory").exists())

    def test_binary_change_is_saved_in_the_patch(self):
        data = bytes(range(256)) * 4
        (self.done / "tool.bin").write_bytes(data)
        base.run("git", "add", "tool.bin", cwd=self.done)
        base.run("git", "commit", "-qm", "binary", cwd=self.done)
        (self.done / "tool.bin").write_bytes(data[::-1])
        self.sweep("--apply")
        patch = next(self.salvage().glob("*.diff"))
        self.assertNotIn(b"Binary files", patch.read_bytes())
        copy = self.root / "restore"
        base.run("git", "clone", "-q", str(self.repo), str(copy))
        base.run("git", "checkout", "-q", "task-done", cwd=copy)
        base.run("git", "apply", str(patch), cwd=copy)
        self.assertEqual((copy / "tool.bin").read_bytes(), data[::-1])

    def test_a_second_apply_keeps_the_earlier_salvage_files(self):
        self.sweep("--apply")
        first = {p.name: p.read_bytes() for p in self.salvage().iterdir()}
        self.assertIn("unpushed.bundle", first)
        again = self.add_worktree(self.repo, self.done.parent / "task-again", "task-again")
        (again / "more.txt").write_text("more\n")
        base.run("git", "add", "more.txt", cwd=again)
        base.run("git", "commit", "-qm", "more", cwd=again)
        (again / "a.txt").write_text("dirty again\n")
        self.set_isolation(self.live, self.elsewhere, again)
        self.sweep("--apply")
        later = {p.name: p.read_bytes() for p in self.salvage().iterdir()}
        for name, content in first.items():
            self.assertEqual(later[name], content, name)
        self.assertGreater(len(later), len(first))
        self.assertTrue(any(n.startswith("unpushed.") and n != "unpushed.bundle" for n in later))


if __name__ == "__main__":
    unittest.main()
