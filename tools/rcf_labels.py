#!/usr/bin/env python3
"""Create or recolour the shared issue label palette in ONE repository.

    python3 tools/rcf_labels.py <owner>/<repo>             # create and recolour
    python3 tools/rcf_labels.py <owner>/<repo> --dry-run   # print the plan, change nothing
    python3 tools/rcf_labels.py <owner>/<repo> --check     # exit 1 on drift, change nothing

The palette is tools/labels.json. The tool reads the profile kind from .archon/factory.json on the repository's
default branch: `oracle` and `product` are the rcf family, `site`, `service` and `pack` the Software Factory family
(sf). A palette label whose `create_for` names that family is created when the repository lacks it; a label with an
empty `create_for` is recoloured only when the repository already has it. A label of the other family is never created
or recoloured: the tool lists the ones the repository has, so the operator can delete them by hand. With no descriptor
or an unknown kind the tool creates nothing. A label outside the palette is never touched, and no label is ever
deleted. Label names match without regard to case, as on GitHub. The tool needs `gh` with write access to the
repository's labels. It exits with 1 on drift or with no known kind (--check), or when gh failed.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".shared"))
import rcf  # noqa: E402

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


def family_of(kind: object) -> str | None:
    """The label family of a profile kind: rcf, sf, or None for no known kind."""
    return "rcf" if kind in rcf.RCF_PROFILES else "sf" if kind in rcf.SF_PROFILES else None


def read_kind(repo: str) -> tuple[object, str]:
    """(profile kind, reason) from the descriptor on the default branch. The kind is None, with a reason, when there is
    no descriptor or it is not a JSON object. No other descriptor value leaves this function."""
    try:
        done = subprocess.run(["gh", "api", "-H", "Accept: application/vnd.github.raw",
                               "repos/" + repo + "/contents/" + rcf.DESCRIPTOR_FILE],
                              capture_output=True, text=True, encoding="utf-8")
    except OSError as exc:
        raise SystemExit("gh cannot run: " + str(exc))
    if done.returncode != 0:
        if "404" in done.stderr or "Not Found" in done.stderr:
            return None, "no " + rcf.DESCRIPTOR_FILE + " on the default branch"
        raise SystemExit("gh api failed: " + (done.stderr or done.stdout).strip())
    try:
        descriptor = json.loads(done.stdout)
    except ValueError:
        descriptor = None
    if not isinstance(descriptor, dict):
        return None, rcf.DESCRIPTOR_FILE + " is not a JSON object"
    return descriptor.get("profile"), rcf.DESCRIPTOR_FILE + " names no known profile"


def plan(palette: list[dict], existing: list[dict], family: str) -> tuple[list[tuple[str, dict]], list[dict]]:
    """One (action, label) pair per palette label of the family that needs a change (create, update), and the
    labels of the other family that the repository has."""
    have = {str(item["name"]).lower(): item for item in existing}
    steps, other = [], []
    for label in palette:
        found = have.get(label["name"].lower())
        mine = family in label["create_for"]
        if label["create_for"] and not mine:
            if found is not None:
                other.append(label)
        elif found is None:
            if mine:
                steps.append(("create", label))
        elif (str(found.get("color", "")).upper() != label["color"].upper()
              or (found.get("description") or "") != label["description"]):
            steps.append(("update", label))
    return steps, other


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
    kind, reason = read_kind(args.repo)
    family = family_of(kind)
    if family is None:
        print("create nothing: " + reason)
        return 1 if args.check else 0
    print("profile %s: labels of the %s family" % (kind, family))
    palette = load_palette()
    try:
        existing = json.loads(gh("label", "list", "-R", args.repo, "--json", "name,color,description", "-L", "300"))
    except ValueError as exc:
        raise SystemExit("gh label list gave no JSON: " + str(exc))
    steps, other = plan(palette, existing, family)
    present = {str(item["name"]).lower() for item in existing}
    skipped = sum(1 for label in palette if family not in label["create_for"] and label["name"].lower() not in present)
    verb = {"create": "create", "update": "recolour"}
    for action, label in steps:
        print(("drift: " if args.check else "would " if args.dry_run else "") + verb[action] + " "
              + label["name"] + " #" + label["color"])
        if not (args.check or args.dry_run):
            gh("label", "create", label["name"], "-R", args.repo, "--color", label["color"],
               "--description", label["description"], "--force")
    created = sum(1 for action, _ in steps if action == "create")
    updated = len(steps) - created
    unchanged = len(palette) - len(steps) - skipped - len(other)
    for label in other:
        print("other family: " + label["name"] + " (delete it by hand if no binding uses it)")
    summary = ("%d to create, %d to recolour" if args.check or args.dry_run else "%d created, %d recoloured") \
        % (created, updated)
    print(summary + ", %d unchanged, %d absent (not created here), %d of the other family"
          % (unchanged, skipped, len(other)))
    return 1 if args.check and steps else 0


if __name__ == "__main__":
    sys.exit(main())
