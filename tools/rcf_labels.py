#!/usr/bin/env python3
"""Create or recolour the shared issue label palette in ONE repository.

    python3 tools/rcf_labels.py <owner>/<repo>             # create and recolour
    python3 tools/rcf_labels.py <owner>/<repo> --dry-run   # print the plan, change nothing
    python3 tools/rcf_labels.py <owner>/<repo> --check     # exit 1 on drift, change nothing

The palette is tools/labels.json. A label marked "everywhere" (Archon and pack labels) is created when the repository
lacks it. Every other palette label is recoloured only when the repository already has it. A label outside the
palette is never touched or deleted. Label names match without regard to case, as on GitHub. The tool needs `gh`
with write access to the repository's labels. It exits with 1 on drift (--check) or when gh failed.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

PALETTE = Path(__file__).resolve().with_name("labels.json")


def load_palette(path: Path = PALETTE) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def gh(*args: str) -> str:
    try:
        done = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")
    except OSError as exc:
        raise SystemExit("gh cannot run: " + str(exc))
    if done.returncode != 0:
        raise SystemExit("gh " + " ".join(args[:2]) + " failed: " + (done.stderr or done.stdout).strip())
    return done.stdout


def plan(palette: list[dict], existing: list[dict]) -> list[tuple[str, dict]]:
    """One (action, label) pair per palette label that needs a change: create, update."""
    have = {str(item["name"]).lower(): item for item in existing}
    steps = []
    for label in palette:
        found = have.get(label["name"].lower())
        if found is None:
            if label["everywhere"]:
                steps.append(("create", label))
        elif (str(found.get("color", "")).upper() != label["color"].upper()
              or (found.get("description") or "") != label["description"]):
            steps.append(("update", label))
    return steps


def main() -> int:
    parser = argparse.ArgumentParser(description="Create or recolour the shared issue label palette in one "
                                                 "repository.")
    parser.add_argument("repo", help="<owner>/<repo>")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="exit 1 on drift; change nothing")
    mode.add_argument("--dry-run", action="store_true", help="print the plan; change nothing")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", args.repo):
        raise SystemExit("The repository must be <owner>/<repo>.")
    palette = load_palette()
    try:
        existing = json.loads(gh("label", "list", "-R", args.repo, "--json", "name,color,description", "-L", "300"))
    except ValueError as exc:
        raise SystemExit("gh label list gave no JSON: " + str(exc))
    steps = plan(palette, existing)
    present = {str(item["name"]).lower() for item in existing}
    skipped = sum(1 for label in palette if not label["everywhere"] and label["name"].lower() not in present)
    verb = {"create": "create", "update": "recolour"}
    for action, label in steps:
        print(("drift: " if args.check else "would " if args.dry_run else "") + verb[action] + " "
              + label["name"] + " #" + label["color"])
        if not (args.check or args.dry_run):
            gh("label", "create", label["name"], "-R", args.repo, "--color", label["color"],
               "--description", label["description"], "--force")
    created = sum(1 for action, _ in steps if action == "create")
    updated = len(steps) - created
    unchanged = len(palette) - len(steps) - skipped
    summary = ("%d to create, %d to recolour" if args.check or args.dry_run else "%d created, %d recoloured") \
        % (created, updated)
    print(summary + ", %d unchanged, %d absent (not created here)" % (unchanged, skipped))
    return 1 if args.check and steps else 0


if __name__ == "__main__":
    sys.exit(main())
