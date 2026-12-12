#!/usr/bin/env python3
"""Put a factory pull request that the land policy allows into the merge queue, or take it out again.

    python3 tools/land_queue.py enqueue --repo <owner>/<repo> --pr <n> --app-login <login> --policy <land.md>
    python3 tools/land_queue.py disarm --repo <owner>/<repo> --pr <n>

`.github/workflows/land-queue.yml` runs it from a checkout of the default branch, so a pull request cannot change the
rules it is checked by. `enqueue` reads the pull request, its reviews, its files and each approver's permission from
GitHub (never from the event), checks the land rules and, when they hold, arms auto-merge pinned to the head:
`gh pr merge --auto --merge --match-head-commit <sha>`. The branch rules then wait for the required checks and put the
pull request into the merge queue. When a rule fails, it disarms. `disarm` turns auto-merge off and takes the pull
request out of the queue. The protected paths are read from the `Protected paths:` line of the land policy; that file
is their only copy.

It prints one JSON line: {"pr", "head", "action", "codes"}, with reason codes only, never file names or review text.
A refusal is a normal outcome (exit 0). It exits non-zero when gh fails, so the run shows red. It needs `gh` with a
token that may merge pull requests. It goes away when the forge's land merge step can use the merge queue itself
(docs/profiles.md, "Upstream request: merge-queue mode").
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

WRITE = {"admin", "write"}  # the `permission` of the collaborator permission API; maintain reads as write
DECIDING = {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}  # a COMMENTED review changes no reviewer's state

STATE = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    id autoMergeRequest { enabledAt } mergeQueueEntry { id } } } }"""
DISABLE = "mutation($id: ID!) { disablePullRequestAutoMerge(input: {pullRequestId: $id}) { clientMutationId } }"
DEQUEUE = "mutation($id: ID!) { dequeuePullRequest(input: {id: $id}) { clientMutationId } }"


class GhError(Exception):
    pass


def protected_paths(land_md: str) -> list[str]:
    """The backticked items after `Protected paths:` on its line; empty when the line is missing or empty."""
    for line in land_md.splitlines():
        if "Protected paths:" in line:
            return re.findall(r"`([^`]+)`", line.split("Protected paths:", 1)[1])
    return []


def protected(path: str, patterns: list[str]) -> bool:
    """A pattern ending in `/**` covers everything below its folder; any other pattern is an exact path."""
    for pattern in patterns:
        if pattern.endswith("/**"):
            if path.startswith(pattern[:-2]):
                return True
        elif path == pattern:
            return True
    return False


def latest_states(reviews: list[dict]) -> dict[str, dict]:
    """Each reviewer's latest review that decides (approved, changes requested or dismissed), in GitHub's order."""
    latest = {}
    for review in reviews:
        if review.get("state") in DECIDING and review.get("user"):
            latest[review["user"]["login"]] = review
    return latest


def approvers_at_head(pr: dict, reviews: list[dict]) -> list[str]:
    head = pr["head"]["sha"]
    return sorted(login for login, review in latest_states(reviews).items()
                  if review["state"] == "APPROVED" and review.get("commit_id") == head)


def decide(pr: dict, reviews: list[dict], permissions: dict[str, str], files: list[dict] | None, land_md: str | None,
           app_login: str) -> list[str]:
    """Reason codes that refuse the enqueue; an empty list allows it. `files` is None when the list is incomplete,
    `land_md` None when the policy cannot be read, `permissions` maps an approver's login to its permission."""
    codes = []
    if not app_login:
        codes.append("app_login_unset")
    if pr["user"]["login"] != app_login or pr["user"].get("type") != "Bot":
        codes.append("author_not_app")
    if (pr.get("state") != "open" or pr.get("draft")
            or pr["base"]["ref"] != pr["base"]["repo"]["default_branch"]):
        codes.append("pr_not_open")
    if any(review["state"] == "CHANGES_REQUESTED" for review in latest_states(reviews).values()):
        codes.append("changes_requested")
    approvers = approvers_at_head(pr, reviews)
    if not approvers:
        codes.append("no_approval_at_head")
    elif not any(permissions.get(login) in WRITE for login in approvers):
        codes.append("approver_without_write")
    patterns = protected_paths(land_md or "")
    if not patterns:
        codes.append("policy_unreadable")
    if files is None:
        codes.append("files_unreadable")
    elif patterns and any(protected(item.get(key) or "", patterns) for item in files
                          for key in ("filename", "previous_filename") if item.get(key)):
        codes.append("protected_path")
    return codes


def gh(*args: str) -> str:
    try:
        done = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")
    except OSError as exc:
        raise GhError("gh cannot run: " + str(exc))
    if done.returncode != 0:
        raise GhError("gh " + " ".join(args[:2]) + " failed: " + (done.stderr or done.stdout).strip()[:300])
    return done.stdout


def gh_pages(path: str) -> list:
    """Every item of a paginated REST list. `gh api --paginate` prints one JSON array per page."""
    text, items, at = gh("api", "--paginate", path), [], 0
    decoder = json.JSONDecoder()
    while at < len(text):
        if text[at].isspace():
            at += 1
            continue
        page, at = decoder.raw_decode(text, at)
        items.extend(page)
    return items


def pr_state(repo: str, number: int) -> dict:
    owner, name = repo.split("/", 1)
    answer = json.loads(gh("api", "graphql", "-f", "query=" + STATE, "-f", "owner=" + owner, "-f", "name=" + name,
                           "-F", "number=%d" % number))
    return answer["data"]["repository"]["pullRequest"]


def disarm(repo: str, number: int) -> bool:
    """Turn auto-merge off and leave the merge queue. True when there was something to undo."""
    state = pr_state(repo, number)
    if state.get("autoMergeRequest"):
        gh("api", "graphql", "-f", "query=" + DISABLE, "-f", "id=" + state["id"])
    if state.get("mergeQueueEntry"):
        gh("api", "graphql", "-f", "query=" + DEQUEUE, "-f", "id=" + state["id"])
    return bool(state.get("autoMergeRequest") or state.get("mergeQueueEntry"))


def enqueue(repo: str, number: int, app_login: str, policy: Path) -> dict:
    pr = json.loads(gh("api", "repos/%s/pulls/%d" % (repo, number)))
    reviews = gh_pages("repos/%s/pulls/%d/reviews?per_page=100" % (repo, number))
    files = gh_pages("repos/%s/pulls/%d/files?per_page=100" % (repo, number))
    if len(files) != pr.get("changed_files"):  # the files API stops at 3000
        files = None
    permissions = {login: json.loads(gh("api", "repos/%s/collaborators/%s/permission" % (repo, login)))["permission"]
                   for login in approvers_at_head(pr, reviews)}
    try:
        land_md = policy.read_text(encoding="utf-8")
    except OSError:
        land_md = None
    head = pr["head"]["sha"]
    codes = decide(pr, reviews, permissions, files, land_md, app_login)
    if codes:
        action = "disarmed" if pr.get("state") == "open" and disarm(repo, number) else "refused"
    else:
        gh("pr", "merge", str(number), "--repo", repo, "--auto", "--merge", "--match-head-commit", head)
        action = "queued"
    return {"pr": number, "head": head, "action": action, "codes": codes}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Put an allowed factory pull request into the merge queue.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("enqueue", "disarm"):
        command = commands.add_parser(name)
        command.add_argument("--repo", required=True, help="<owner>/<repo>")
        command.add_argument("--pr", required=True, type=int)
        if name == "enqueue":
            command.add_argument("--app-login", required=True, help="the factory App's bot login, <slug>[bot]")
            command.add_argument("--policy", required=True, type=Path, help="the land policy, land.md")
    args = parser.parse_args(argv)
    try:
        if args.command == "enqueue":
            result = enqueue(args.repo, args.pr, args.app_login, args.policy)
        else:
            result = {"pr": args.pr, "action": "disarmed" if disarm(args.repo, args.pr) else "none", "codes": []}
    except (GhError, KeyError, TypeError, ValueError) as exc:
        print("land_queue: " + str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
