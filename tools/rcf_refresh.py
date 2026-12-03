#!/usr/bin/env python3
"""Merge the target branch into ONE project's open factory PRs that are behind it or conflict with it.

    python3 tools/rcf_refresh.py /path/to/project            # dry run: list the PRs and what the merge would do
    python3 tools/rcf_refresh.py /path/to/project --apply    # merge, sign, push without force

Every run appends to the project's decision log, so open PRs conflict after another PR merges. With the decision log
marked `merge=union` in the project's .gitattributes, git merges those appended lines without a conflict. This tool
does the merge that preflight does when the policy sets `refresh_prs: true`, on demand, for example right after a merge.

Only an open PR on a factory run branch, not from a fork, with base target_branch, that GitHub shows as behind or
conflicting is touched. The merge is computed without a checkout, with the target's .gitattributes. A merge that still
conflicts is not pushed; the tool lists its files. --apply needs FACTORY_SIGNING_CONFIG: the merge commit is signed with
the automation identity and verified before the push. A PR that is ready goes back to draft first, because the push
starts its checks again; `rcf_ready.py` or the next run marks it ready when they pass. If FACTORY_GH_TOKEN is set (like FACTORY_SIGNING_CONFIG, in the environment), every gh call, fetch and push uses that
token and no other credential; the remote must then be an HTTPS URL. It exits with 1 when an error occurred.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".shared"))
import rcf  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Merge the target into one project's open factory PRs that are "
                                                 "behind it or conflict with it.")
    parser.add_argument("project", help="the project's checkout")
    parser.add_argument("--apply", action="store_true", help="merge, sign and push (default: list only)")
    args = parser.parse_args()
    repo = Path(args.project).resolve()
    try:
        policy = json.loads((repo / rcf.POLICY_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(rcf.POLICY_FILE + " cannot be read in " + str(repo) + ": " + str(exc))
    if not isinstance(policy, dict):
        raise SystemExit(rcf.POLICY_FILE + " is not a JSON object")
    if policy.get("publication", "pull-request") != "pull-request":
        print("The project publishes without PRs; nothing to do.")
        return 0
    remote, target = str(policy.get("target_remote", "origin")), str(policy.get("target_branch", "main"))
    for value in (remote, target):
        if not re.fullmatch(r"[A-Za-z0-9._/-]+", value) or ".." in value:
            raise SystemExit("Invalid target_remote or target_branch in " + rcf.POLICY_FILE)
    found = rcf.refresh_open_prs(repo, remote, target, apply=args.apply)
    conflicted = {c["pr"] for c in found["conflicts"]}
    for url in found["refreshed"] if args.apply else [u for u in found["candidates"] if u not in conflicted]:
        print(("merged " + target + " into: " if args.apply else "would merge " + target + " into: ") + url)
    for url in found["drafted"]:
        print("put back to draft before the push: " + url)
    for error in found["draft_errors"]:
        print("warning: " + error, file=sys.stderr)
    for item in found["conflicts"]:
        print("conflict, left for the owner: " + item["pr"] + " (" + ", ".join(item["files"]) + ")")
    if found.get("merge_queue"):
        print(target + " has a merge queue: PRs that are only behind are left to it.")
    elif not found["candidates"] and not found["errors"]:
        print("No open factory PR is behind " + target + ".")
    for error in found["errors"]:
        print("error: " + error, file=sys.stderr)
    return 1 if found["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
