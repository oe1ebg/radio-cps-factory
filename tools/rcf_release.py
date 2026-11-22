#!/usr/bin/env python3
"""Pin the installed radio-cps-factory pack to a release, or point it back at this checkout.

    python3 tools/rcf_release.py v2.0.0     # extract tag v2.0.0 and point ~/.archon/workflows/radio-cps-factory at it
    python3 tools/rcf_release.py --dev      # point it at this checkout (development; edits apply to new runs)
    python3 tools/rcf_release.py --show     # print where it points

Runs freeze the pack they start with, so a release only changes new runs. Releases are extracted with
`git archive` into ~/.archon/radio-cps-factory/releases/<tag>/; no worktree is created. The tag must be
signed and verify against the repository's allowed signers. `archon plugin add` is not used because it
cannot install a private repository, and an installed pack cannot include Archon's bundled workflows.
"""
from __future__ import annotations

import argparse
import io
import os
from pathlib import Path
import subprocess
import sys
import tarfile

PACK = ".archon/workflows/radio-cps-factory"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("tag", nargs="?")
    parser.add_argument("--dev", action="store_true")
    parser.add_argument("--show", action="store_true")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    home = Path(os.environ.get("ARCHON_HOME", Path.home() / ".archon"))
    link = home / "workflows" / "radio-cps-factory"
    if args.show:
        print(link, "->", os.readlink(link) if link.is_symlink() else "not installed")
        return 0
    if args.dev:
        target = repo / PACK
    elif args.tag:
        verify = subprocess.run(["git", "verify-tag", args.tag], cwd=repo, capture_output=True, text=True)
        if verify.returncode != 0:
            raise SystemExit("Tag " + args.tag + " is missing or its signature does not verify: " + verify.stderr.strip())
        target = home / "radio-cps-factory" / "releases" / args.tag
        if not target.exists():
            archive = subprocess.run(["git", "archive", "--format=tar", args.tag, PACK], cwd=repo, capture_output=True, check=True)
            staging = target.with_name(args.tag + ".partial")
            with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
                members = [m for m in tar.getmembers() if m.name.startswith(PACK + "/") and ".." not in m.name.split("/")]
                for member in members:
                    member.name = member.name[len(PACK) + 1:]
                tar.extractall(staging, members=[m for m in members if m.name])
            staging.rename(target)
    else:
        parser.error("name a tag, --dev or --show")
    if link.exists() and not link.is_symlink():
        raise SystemExit(str(link) + " is not a symlink; move it away first")
    link.parent.mkdir(parents=True, exist_ok=True)
    temporary = link.with_name(link.name + ".new")
    if temporary.is_symlink():
        temporary.unlink()
    temporary.symlink_to(target)
    temporary.replace(link)
    print(link, "->", target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
