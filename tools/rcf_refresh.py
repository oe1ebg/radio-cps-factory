#!/usr/bin/env python3
"""Merge the target branch into ONE project's open factory PRs that are behind it.

    python3 tools/rcf_refresh.py /path/to/project            # dry run: list the PRs and what the merge would do
    python3 tools/rcf_refresh.py /path/to/project --apply    # merge, check, sign, push without force

This is the refresh of the rcf-refresh workflow (.shared/refresh.py, docs/architecture.md "Refresh of open PRs"), on
demand and with the same rules. It works without the policy key refresh_prs, which opts a project into the workflow.

Only an open PR on a factory run branch, not from a fork, with base target_branch, that does not have the target is
touched, and only when all of its own commits carry the automation signature and no live run has its branch. The merge
is signed with the automation identity (FACTORY_SIGNING_CONFIG, needed for the dry run too) and pushed only when it is
clean and the checks of the target's policy pass on it. A conflict or a failed check pushes nothing: with --apply the PR
gets the label factory:conflict and a comment, and is left alone until the label is removed. The dry run runs no check
and changes nothing. Drafts and comments go through `archon forge`, with the credential of Archon's forge config. If
FACTORY_GH_TOKEN is set, every gh call, fetch and push uses that token and no other credential, Archon's forge must act
as the same account, and the remote must be an HTTPS URL. In App mode (the App settings in the shell or in ~/.archon/.env) the tool mints a token for exactly the project's repository with only the permissions of PERMISSIONS, and uses it for every gh, git and archon forge call; Archon serves tokens only to its own runs. Without App settings nothing changes. The tool needs `gh`, `archon` and Archon's forge config
(docs/setup.md, machine setup step 7), without --apply too. FACTORY_GH_TOKEN, the App settings and FACTORY_SIGNING_CONFIG come from the shell, else from ~/.archon/.env (the shell wins per name); the tool refuses when together they set a token and App settings (naming the file only if it supplied one of them), and refuses an existing file it cannot read. The policy's deny-list variables (deny_list_env, also an
oracle's own) and, for analysis PRs, the data folder variable come from the shell's environment only. Without the deny-list variables the comment names no file or check. It exits with 1 when an error
occurred.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".shared"))
import rcf  # noqa: E402
import refresh  # noqa: E402

# Merges can touch .github/workflows/, hence workflows. issues: the conflict label is created when it is missing.
PERMISSIONS = {"contents": "write", "workflows": "write", "pull_requests": "write", "issues": "write",
               "checks": "read", "statuses": "read"}
# Without --apply the tool only lists: it gets a read-only token.
LIST_PERMISSIONS = {"contents": "read", "pull_requests": "read", "checks": "read", "statuses": "read"}


def main() -> int:
    parser = argparse.ArgumentParser(description="Merge the target into one project's open factory PRs that are "
                                                 "behind it.")
    parser.add_argument("project", help="the project's checkout")
    parser.add_argument("--apply", action="store_true", help="merge, check and push (default: list only)")
    args = parser.parse_args()
    repo = Path(args.project).resolve()
    try:
        rcf.load_policy(rcf.checkout_reader(repo))
        _, remote, _ = rcf.checkout_target(repo)
        rcf.use_tool_app_token(repo, remote, PERMISSIONS if args.apply else LIST_PERMISSIONS)
    except ValueError as exc:
        raise SystemExit(str(exc))
    logs = Path(tempfile.mkdtemp(prefix="rcf-refresh-logs-"))
    found = refresh.refresh_prs(repo, apply=args.apply, logs=logs)
    if not found["check_failures"]:
        rcf.remove_tree(logs)
    target = found["target"]
    if found["locked"]:
        print("Another refresh of this repository is running; nothing done.")
    for url in found["refreshed"] if args.apply else found["candidates"]:
        print(("merged " if args.apply else "would merge ") + target + " into: " + url)
    for url in found["drafted"]:
        print("put back to draft before the push: " + url)
    for url in found["readied"]:
        print("checks passed, marked ready again: " + url)
    for item in found["waiting"]:
        print("stays a draft (" + item["state"] + ": " + ", ".join(item["reasons"]) + "): " + item["pr"])
    for error in found["draft_errors"]:
        print("warning: " + error, file=sys.stderr)
    for item in found["conflicts"]:
        state = "labelled " + rcf.CONFLICT_LABEL if item["pr"] in found["labelled"] else "nothing pushed"
        print("conflict, " + state + ": " + item["pr"] + " (" + ", ".join(item["files"]) + ")")
    for item in found["check_failures"]:
        state = "labelled " + rcf.CONFLICT_LABEL if item["pr"] in found["labelled"] else "nothing pushed"
        print("checks failed, " + state + ": " + item["pr"] + " (" + ", ".join(item["checks"]) + "); logs in "
              + str(logs))
    for item in found["skipped"]:
        print("skipped (" + item["reason"] + "): " + item["pr"])
    for url in found["queued"]:
        print("left to the merge queue: " + url)
    for error in found["errors"]:
        print("error: " + error, file=sys.stderr)
    done = ("locked", "candidates", "conflicts", "skipped", "queued", "errors")
    if not any(found[key] for key in done):
        print("No open factory PR is behind " + target + ".")
    return 1 if found["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
