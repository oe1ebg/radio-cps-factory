#!/usr/bin/env python3
"""Mark ONE project's factory draft PRs ready for review once they pass the ready rule.

    python3 tools/rcf_ready.py /path/to/project            # dry run: list the PRs it would mark ready
    python3 tools/rcf_ready.py /path/to/project --apply    # mark them ready

`publish` opens every PR as a draft, and the `ci` gate marks it ready when its checks have passed. A PR to a stack
parent's branch stays a draft after its parent is merged and GitHub retargets it to the target branch. A PR whose
checks finished after the run also stays a draft. Every rcf-deliver run applies the rule in preflight; this tool does
the same on demand, for example right after a merge.

A PR is marked ready only when it is an open draft, not from a fork, its head is a factory run branch, its base is
the policy's target_branch, it does not carry the label factory:conflict, GitHub shows no conflict, and every check of its head commit has finished without
failure (at least one check exists; the policy key ci_checks: false skips this last point). Every other draft stays
a draft, and the tool says why. The tool reads PRs with `gh` in the project's checkout, marks them ready with
`archon forge pr.ready`, and merges nothing. It needs `gh`, `archon` and Archon's forge config (docs/setup.md,
machine setup step 7), without --apply too. FACTORY_GH_TOKEN and the App settings come from the shell, else from ~/.archon/.env (the shell wins per name); the tool refuses when together they set a token and App settings (naming the file only if it supplied one of them), and refuses an existing file it cannot read. If FACTORY_GH_TOKEN is set, every gh call uses that
token, and Archon's forge credential must belong to the same account. In App mode (the App settings in the shell or in ~/.archon/.env) the tool mints a token for exactly the project's repository with only the permissions of PERMISSIONS, and uses it for every gh, git and archon forge call; Archon serves tokens only to its own runs. Without App settings nothing changes. It exits with 1 when gh or the forge failed.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".shared"))
import rcf  # noqa: E402

# It lists and views PRs with their check rollup, and pr.ready is a pull request write.
PERMISSIONS = {"pull_requests": "write", "checks": "read", "statuses": "read"}
# Without --apply the tool only lists: it gets a read-only token.
LIST_PERMISSIONS = {"pull_requests": "read", "checks": "read", "statuses": "read"}


def main() -> int:
    parser = argparse.ArgumentParser(description="Mark one project's factory draft PRs ready once they pass "
                                                 "the ready rule.")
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
    try:
        _, remote, target = rcf.checkout_target(repo)
    except ValueError as exc:
        raise SystemExit(str(exc) + " in " + rcf.POLICY_FILE)
    try:
        rcf.use_tool_app_token(repo, remote, PERMISSIONS if args.apply else LIST_PERMISSIONS)
    except ValueError as exc:
        raise SystemExit(str(exc))
    found = rcf.ready_green_prs(repo, remote, target, apply=args.apply, require_checks=policy.get("ci_checks", True))
    for url in found["ready"] if args.apply else found["candidates"]:
        print(("ready: " if args.apply else "would mark ready: ") + url)
    for item in found["waiting"]:
        names = item["failed"] + item["unfinished"]
        print("stays a draft: " + item["pr"] + " (" + item["state"].lower() + ": " + ", ".join(item["reasons"])
              + ("; " + ", ".join(names) if names else "") + ")")
    if not found["candidates"] and not found["waiting"] and not found["errors"]:
        print("No draft PR goes to " + target + ".")
    for error in found["errors"]:
        print("error: " + error, file=sys.stderr)
    return 1 if found["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
