#!/usr/bin/env python3
"""Mark ONE project's stacked factory PRs ready for review once their parent is merged.

    python3 tools/rcf_ready.py /path/to/project            # dry run: list the PRs it would mark ready
    python3 tools/rcf_ready.py /path/to/project --apply    # mark them ready

`publish` opens a PR to a stack parent's branch as a draft. When the parent is merged, GitHub retargets the PR to
the target branch, but the PR stays a draft. Every rcf-deliver run marks such PRs ready in preflight; this tool does
the same on demand, for example right after a merge.

A PR is marked ready only when it is an open draft, not from a fork, its head is a factory run branch, its base is
the policy's target_branch, and its body has the note that publish writes for a stacked PR. Every other draft stays a
draft. The tool runs `gh` in the project's checkout and merges nothing. It exits with 1 when gh failed.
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
    parser = argparse.ArgumentParser(description="Mark one project's stacked factory PRs ready once their base is "
                                                 "the target branch.")
    parser.add_argument("project", help="the project's checkout")
    parser.add_argument("--apply", action="store_true", help="mark the PRs ready (default: list them only)")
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
    target = str(policy.get("target_branch", "main"))
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", target) or ".." in target:
        raise SystemExit("Invalid target_branch in " + rcf.POLICY_FILE)
    found = rcf.ready_stacked_prs(repo, target, apply=args.apply)
    for url in found["ready"] if args.apply else found["candidates"]:
        print(("ready: " if args.apply else "would mark ready: ") + url)
    if not found["candidates"] and not found["errors"]:
        print("No stacked draft PR goes to " + target + ".")
    for error in found["errors"]:
        print("error: " + error, file=sys.stderr)
    return 1 if found["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
