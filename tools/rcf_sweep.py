#!/usr/bin/env python3
"""Remove the worktrees that Archon runs left behind in ONE project, after saving their work.

    python3 tools/rcf_sweep.py /path/to/project            # dry run: list what would be removed
    python3 tools/rcf_sweep.py /path/to/project --apply    # salvage, then remove

Scope is the project's own repository only. `archon isolation cleanup` and `archon complete` act on every
registered project; this tool does not call them. It calls two read-only Archon commands:
`archon isolation list` and `archon workflow runs --all --json`.

A worktree is a candidate only if Archon created it for a run: `archon isolation list` shows its path and
the path is under <ARCHON_HOME>/workspaces/. Every other worktree is kept, and so is a locked worktree and
a worktree whose run is running, pending, paused or failed (a failed run can resume). If Archon cannot tell which runs are live or which
worktrees it created, `--apply` refuses.

Before removal, the tool saves under <ARCHON_HOME>/factory/salvage/<date>-<project>/: commits that are on
no remote (a git bundle, and refs under refs/salvage/), uncommitted changes (a diff), untracked files (an
archive) and ignored files (a second archive).
"""
from __future__ import annotations

import argparse
from datetime import date
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

# `archon workflow resume` accepts a failed or a paused run, so a failed run is live too.
LIVE = ("running", "pending", "paused", "failed")
RUN_LIMIT = 1000
KEEP = "keep (%s)"


class Unavailable(Exception):
    """Archon did not give a complete answer."""


def git(repo: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if check and result.returncode != 0:
        raise SystemExit("git " + " ".join(args[:2]) + " failed: " + result.stderr.strip())
    return result.stdout.strip()


def git_files(path: Path, *args: str) -> bytes:
    """NUL-separated file names; bytes, because a file name need not be valid text."""
    result = subprocess.run(["git", "ls-files", "-z", *args], cwd=path, capture_output=True)
    if result.returncode != 0:
        raise SystemExit("git ls-files failed in " + str(path))
    return result.stdout


def archive(path: Path, names: bytes, target: Path) -> None:
    subprocess.run(["tar", "czf", str(target), "--null", "-T", "-"], cwd=path, input=names, check=True)


def fresh(path: Path) -> Path:
    """The first name like `path` that does not exist yet; an earlier salvage file is never overwritten."""
    candidate, number = path, 1
    while candidate.exists() or candidate.is_symlink():
        candidate = path.with_name("%s.%d%s" % (path.stem, number, path.suffix))
        number += 1
    return candidate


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


def archon(repo: Path, *args: str) -> str:
    exe = shutil.which("archon")
    if not exe:
        raise Unavailable("the archon command is not on PATH")
    try:
        result = subprocess.run([exe, *args], cwd=repo, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Unavailable("archon %s did not run: %s" % (" ".join(args[:2]), type(error).__name__))
    if result.returncode != 0:
        raise Unavailable("archon %s failed with exit code %d" % (" ".join(args[:2]), result.returncode))
    return result.stdout


def run_worktree_paths(repo: Path) -> set[Path]:
    """Paths of the environments Archon created and still records as active, for all projects.

    `archon isolation list` has no JSON output in Archon 0.14, so this reads its `Path:` lines.
    If that format changes, no path matches and every worktree is kept.
    """
    out = archon(repo, "isolation", "list")
    return {Path(m.group(1).strip()).resolve() for m in re.finditer(r"^\s+Path:\s+(.+)$", out, re.MULTILINE)}


def live_paths(repo: Path) -> set[Path]:
    """Working paths of runs that Archon still considers live, for all projects.

    The CLI reports `working_path` and `status` per run and `total` per filter, so this tool does not
    read Archon's database.
    """
    paths = set()
    for status in LIVE:
        out = archon(repo, "workflow", "runs", "--all", "--json", "--status", status, "--limit", str(RUN_LIMIT))
        try:
            data = json.loads(out)
            runs, total = data["runs"], data["total"]
            if not isinstance(runs, list) or not isinstance(total, int) or isinstance(total, bool):
                raise TypeError
            paths.update(Path(run["working_path"]).resolve() for run in runs if run.get("working_path"))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise Unavailable("archon workflow runs gave an answer this tool cannot read")
        if total != len(runs):
            raise Unavailable("archon workflow runs gave %d of %d %s runs" % (len(runs), total, status))
    return paths


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("project", type=Path)
    parser.add_argument("--apply", action="store_true", help="salvage and remove; without it, only list")
    args = parser.parse_args()
    listed = worktrees(Path(git(args.project, "rev-parse", "--show-toplevel")))
    repo = Path(listed[0]["worktree"]).resolve()  # the main worktree; it is never a candidate
    home = Path(os.environ.get("ARCHON_HOME", Path.home() / ".archon")).resolve()
    workspaces = home / "workspaces"
    problems = []
    try:
        created = run_worktree_paths(repo)
    except Unavailable as error:
        created = set()
        problems.append("Run worktrees are unknown: %s." % error)
    try:
        live = live_paths(repo)
    except Unavailable as error:
        live = None
        problems.append("Live runs are unknown: %s." % error)
    for problem in problems:
        print(problem, file=sys.stderr)
    if args.apply and problems:
        print("Refusing --apply: nothing was salvaged or removed.", file=sys.stderr)
        return 2
    candidates = []
    for wt in listed[1:]:
        path = Path(wt["worktree"]).resolve()
        if path not in created or workspaces not in path.parents:
            print(KEEP % "not a run worktree", path)
        elif "locked" in wt:
            print(KEEP % "locked", path)
        elif live is None:
            print(KEEP % "live runs unknown", path)
        elif any(path == p or path in p.parents for p in live):
            print(KEEP % "live run", path)
        elif not path.exists():
            candidates.append((path, [], False, b""))
        else:
            unpushed = git(path, "log", "--format=%H", "HEAD", "--not", "--remotes", check=False).split()
            dirty = bool(git(path, "status", "--porcelain", check=False))
            ignored = git_files(path, "--others", "--ignored", "--exclude-standard")
            candidates.append((path, unpushed, dirty, ignored))
    for path, unpushed, dirty, ignored in candidates:
        print("remove" if args.apply else "would remove", path, "(%d unpushed commits%s%s)" % (
            len(unpushed), ", uncommitted changes" if dirty else "", ", ignored files" if ignored else ""))
    if not args.apply:
        print(len(candidates), "worktrees; run again with --apply to salvage and remove them")
        return 0
    salvage = home / "factory" / "salvage" / (date.today().isoformat() + "-" + repo.name)
    saved = any(unpushed or dirty or ignored for _, unpushed, dirty, ignored in candidates)
    if saved:
        salvage.mkdir(parents=True, exist_ok=True)
    refs = []
    for index, (path, unpushed, dirty, ignored) in enumerate(candidates):
        name = "%03d-%s" % (index, path.name)
        if unpushed:
            ref = "refs/salvage/" + name
            git(repo, "update-ref", ref, unpushed[0])
            refs.append(ref)
        if dirty:
            patch = subprocess.run(["git", "diff", "--binary", "HEAD"], cwd=path, capture_output=True)
            fresh(salvage / (name + ".diff")).write_bytes(patch.stdout)
            untracked = git_files(path, "--others", "--exclude-standard")
            if untracked:
                archive(path, untracked, fresh(salvage / (name + ".untracked.tgz")))
        if ignored:
            archive(path, ignored, fresh(salvage / (name + ".ignored.tgz")))
    if refs:
        bundle = fresh(salvage / "unpushed.bundle")
        remotes = [r for r in git(repo, "for-each-ref", "--format=%(refname)", "refs/remotes").split() if r]
        git(repo, "bundle", "create", str(bundle), *refs, *(["--not", *remotes] if remotes else []))
        git(repo, "bundle", "verify", str(bundle))
    missing = [path for path, _, _, _ in candidates if not path.exists()]
    for path, _, _, _ in candidates:
        if path not in missing:
            git(repo, "worktree", "remove", "--force", str(path))
    if missing:  # git keeps a record of a worktree whose directory is gone; prune drops such records
        git(repo, "worktree", "prune")
    print("Removed", len(candidates), "worktrees. Salvage:", salvage if saved else "none needed")
    if refs:
        print("Unpushed commits are kept as", len(refs), "refs under refs/salvage/ and in", salvage / "unpushed.bundle")
    print("Archon may still list these environments; `archon isolation list` shows them, and its own cleanup "
          "reconciles missing paths.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
