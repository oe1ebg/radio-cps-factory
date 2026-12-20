#!/usr/bin/env python3
"""Point the global radio-cps-factory and radio-cps-refresh packs at this checkout, at a signed release, or show
where they point.

    python3 tools/rcf_release.py --dev      # ~/.archon/workflows/radio-cps-factory -> this checkout
                                            # ~/.archon/workflows/radio-cps-refresh -> its packs/radio-cps-refresh
    python3 tools/rcf_release.py v1.0.0     # -> tag v1.0.0, extracted with git archive (no worktree)
    python3 tools/rcf_release.py --show

The repository root is the plugin root of the delivery pack, and packs/radio-cps-refresh is the plugin root of the
refresh pack. A public repository installs them the normal way instead:
`archon plugin add oe1ebg/radio-cps-factory@v1.0.0` and
`archon plugin add oe1ebg/radio-cps-factory/packs/radio-cps-refresh@v1.0.0` (it runs as
`oe1ebg/radio-cps-refresh:rcf-refresh`). Use this tool for development, or while the
repository is private (`archon plugin add` cannot read a private repository). Runs freeze the pack
they start with, so a change here affects only new runs. The tag must be signed and verify.
"""
from __future__ import annotations

import argparse
import io
import os
from pathlib import Path
import subprocess
import sys
import tarfile

REFRESH_PACK = "packs/radio-cps-refresh"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("tag", nargs="?")
    parser.add_argument("--dev", action="store_true")
    parser.add_argument("--show", action="store_true")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    home = Path(os.environ.get("ARCHON_HOME", "").strip() or os.environ.get("ARCHON_INSTALL_HOME", "").strip()
                or Path.home() / ".archon").expanduser()
    folders = [home / "workflows" / "radio-cps-factory", home / "workflows" / "radio-cps-refresh"]
    if args.show:
        for link in folders:
            print(link, "->", os.readlink(link) if link.is_symlink() else "not linked")
        return 0
    if args.dev:
        target = repo
    elif args.tag:
        verify = subprocess.run(["git", "verify-tag", args.tag], cwd=repo, capture_output=True, text=True)
        if verify.returncode != 0:
            raise SystemExit("Tag " + args.tag + " is missing or its signature does not verify: " + verify.stderr.strip())
        target = home / "radio-cps-factory" / "releases" / args.tag
        if not target.exists():
            archive = subprocess.run(["git", "archive", "--format=tar", args.tag], cwd=repo, capture_output=True, check=True)
            staging = target.with_name(args.tag + ".partial")
            with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
                members = [m for m in tar.getmembers() if ".." not in m.name.split("/") and not m.name.startswith("/")]
                tar.extractall(staging, members=members)
            staging.rename(target)
    else:
        parser.error("name a tag, --dev or --show")
    links = dict(zip(folders, [target, target / REFRESH_PACK]))
    for link in links:
        if link.exists() and not link.is_symlink():
            raise SystemExit(str(link) + " is not a symlink; move it away first")
    for link, destination in links.items():
        link.parent.mkdir(parents=True, exist_ok=True)
        temporary = link.with_name(link.name + ".new")
        if temporary.is_symlink():
            temporary.unlink()
        temporary.symlink_to(destination)
        temporary.replace(link)
        print(link, "->", destination)
    return 0


if __name__ == "__main__":
    sys.exit(main())
