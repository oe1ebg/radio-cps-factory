#!/usr/bin/env python3
"""Remove leftovers of finished, failed and cancelled runs for ONE project, after saving their work.

    python3 tools/rcf_sweep.py /path/to/project            # dry run: list what would be removed
    python3 tools/rcf_sweep.py /path/to/project --apply    # salvage, then remove

Scope is the project's own repository only. `archon isolation cleanup` and `archon complete` act on every
registered project; this tool does not call them. A worktree whose run is running, pending or paused is
never touched. Before removal, commits that are on no remote go into a git bundle, and uncommitted changes
into a diff plus an archive of untracked files, under ~/.archon/factory/salvage/<date>-<project>/.
"""
from __future__ import annotations

import argparse
from datetime import date
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

LIVE = ("running", "pending", "paused")


def git(repo: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if check and result.returncode != 0:
        raise SystemExit("git " + " ".join(args[:2]) + " failed: " + result.stderr.strip())
    return result.stdout.strip()


def worktrees(repo: Path) -> list[dict[str, str]]:
    items, current = [], {}
    for line in git(repo, "worktree", "list", "--porcelain").splitlines() + [""]:
        if not line:
            if current:
                items.append(current)
            current = {}
        elif " " in line:
            key, value = line.split(" ", 1)
            current[key] = value
        else:
            current[line] = "true"
    return items


def live_paths(home: Path) -> set[str]:
    """Working paths of runs Archon still considers live; read-only access to Archon's database."""
    db = home / "archon.db"
    if not db.exists():
        return set()
    with sqlite3.connect("file:" + str(db) + "?mode=ro", uri=True) as conn:
        rows = conn.execute("select working_path from remote_agent_workflow_runs where status in (?, ?, ?)", LIVE)
        return {str(Path(r[0]).resolve()) for r in rows if r[0]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("project", type=Path)
    parser.add_argument("--apply", action="store_true", help="salvage and remove; without it, only list")
    args = parser.parse_args()
    repo = Path(git(args.project, "rev-parse", "--show-toplevel")).resolve()
    home = Path(os.environ.get("ARCHON_HOME", Path.home() / ".archon"))
    live = live_paths(home)
    salvage = home / "factory" / "salvage" / (date.today().isoformat() + "-" + repo.name)
    candidates = []
    for wt in worktrees(repo)[1:]:
        path = Path(wt["worktree"]).resolve()
        if str(path) in live:
            print("keep (live run)  ", path)
            continue
        if not path.exists():
            candidates.append((wt, path, [], False))
            continue
        unpushed = git(path, "log", "--format=%H", "HEAD", "--not", "--remotes", check=False).split()
        dirty = bool(git(path, "status", "--porcelain", check=False))
        candidates.append((wt, path, unpushed, dirty))
    for wt, path, unpushed, dirty in candidates:
        print("remove" if args.apply else "would remove", path,
              "(%d unpushed commits%s)" % (len(unpushed), ", uncommitted changes" if dirty else ""))
    if not args.apply:
        print(len(candidates), "worktrees; run again with --apply to salvage and remove them")
        return 0
    salvage.mkdir(parents=True, exist_ok=True)
    refs = []
    for index, (wt, path, unpushed, dirty) in enumerate(candidates):
        name = "%03d-%s" % (index, path.name)
        if unpushed:
            ref = "refs/salvage/" + name
            git(repo, "update-ref", ref, unpushed[0])
            refs.append(ref)
        if dirty:
            (salvage / (name + ".diff")).write_text(git(path, "diff", "HEAD", check=False) + "\n", encoding="utf-8")
            untracked = git(path, "ls-files", "--others", "--exclude-standard", "-z", check=False)
            if untracked:
                subprocess.run(["tar", "czf", str(salvage / (name + ".untracked.tgz")), "--null", "-T", "-"],
                               cwd=path, input=untracked, text=True, check=True)
    if refs:
        bundle = salvage / "unpushed.bundle"
        remotes = [r for r in git(repo, "for-each-ref", "--format=%(refname)", "refs/remotes").split() if r]
        git(repo, "bundle", "create", str(bundle), *refs, *(["--not", *remotes] if remotes else []))
        git(repo, "bundle", "verify", str(bundle))
    for wt, path, _, _ in candidates:
        if path.exists():
            git(repo, "worktree", "remove", "--force", str(path))
    git(repo, "worktree", "prune")
    print("Removed", len(candidates), "worktrees. Salvage:", salvage if refs or any(c[3] for c in candidates) else "none needed")
    if refs:
        print("Unpushed commits are kept as", len(refs), "refs under refs/salvage/ and in", salvage / "unpushed.bundle")
    print("Archon may still list these environments; `archon isolation list` shows them, and its own cleanup "
          "reconciles missing paths.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
