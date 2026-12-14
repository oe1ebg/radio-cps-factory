"""Gate action of the rcf-land-queue workflow: keep a factory pull request in the merge queue exactly while the land
policy allows it (docs/profiles.md, "Merge queue step").

rcf.py's main() hands every action that starts with "land_queue_" to run_action. archon serve runs the workflow as the
factory's GitHub App when the Software Factory's land run on the repository ends `stop`, with the pull request's URL
from the land result, one run per repository at a time, so a run reads what the runs before it left. It reads the pull
request, its reviews, its files, each approver's permission and its queue entry from GitHub (never from the land
result) and checks the land rules.
The protected paths come from the `Protected paths:` line of the profile's land policy in the pack this run froze; that
file is their only copy, and nothing is read from the pull request or the checkout.

When the rules hold, it reads everything again; when they still hold, the pull request is not in the queue yet and the
checks at its head are green, it adds it to the merge queue pinned to that head (`enqueuePullRequest`), as the App, so
the queue entry starts the `merge_group` checks. With checks pending or red it waits and changes nothing; the
next land run that stops runs it again. When a rule fails on a pull request the step could have queued (the App's, with no
protected path), it takes it out of the queue (`dequeuePullRequest`). It never touches another pull request.

Its output is {"pr", "head", "action", "codes"}, with reason codes only, never file names or review text. `action` is
`queued`, `in_queue`, `waiting`, `dequeued` or `refused`. A refusal is a normal outcome. A gh failure raises GhError
(a ValueError), so the node fails red. It goes away when the forge's land merge step can use the merge queue itself.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rcf  # noqa: E402

WRITE = {"admin", "write"}  # the `permission` of the collaborator permission API; maintain reads as write
DECIDING = {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}  # a COMMENTED review changes no reviewer's state

STATE = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    id mergeQueueEntry { id } commits(last: 1) { nodes { commit { oid statusCheckRollup { state } } } } } } }"""
ENQUEUE = ("mutation($id: ID!, $head: GitObjectID!) { enqueuePullRequest(input: {pullRequestId: $id, "
           "expectedHeadOid: $head}) { clientMutationId } }")
DEQUEUE = "mutation($id: ID!) { dequeuePullRequest(input: {id: $id}) { clientMutationId } }"


class GhError(ValueError):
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
    """The people whose latest review approves the head. An account of another type (a bot, the App) never counts."""
    head = pr["head"]["sha"]
    return sorted(login for login, review in latest_states(reviews).items()
                  if review["state"] == "APPROVED" and review.get("commit_id") == head
                  and review["user"].get("type") == "User")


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


def ours(codes: list[str]) -> bool:
    """Whether the step could have queued this pull request: the App's, and no protected path. Only those it dequeues."""
    return not {"app_login_unset", "author_not_app", "protected_path"} & set(codes)


def land_policy(kind: str) -> str | None:
    """The land policy of the profile, from the pack this run froze; None when the profile or the file is unknown."""
    if kind not in rcf.SF_PROFILES:
        return None
    try:
        return (rcf.profile_dir(kind) / "factory" / "policy" / "land.md").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


def gh(*args: str) -> str:
    """One gh call with the run's forge credential: in App mode a fresh installation token of the App."""
    done = rcf.forge_execute(["gh", *args], Path.cwd(), timeout=120)
    if done["exit_code"] != 0:
        raise GhError(rcf.mask_forge_token("gh " + " ".join(args[:2]) + " failed: "
                                           + (done["stderr"] or done["stdout"]).strip()[:300]))
    return done["stdout"]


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


def checks_code(state: dict, head: str) -> str | None:
    """None when the checks at the head are green; else checks_red or checks_pending (also for a newer head)."""
    nodes = (state.get("commits") or {}).get("nodes") or [{}]
    commit = nodes[-1].get("commit") or {}
    rollup = (commit.get("statusCheckRollup") or {}).get("state") if commit.get("oid") == head else None
    if rollup == "SUCCESS":
        return None
    return "checks_red" if rollup in ("FAILURE", "ERROR") else "checks_pending"


def check(repo: str, number: int, app_login: str, land_md: str | None) -> tuple[dict, list[str]]:
    """The pull request as GitHub has it now, and the codes of the rules it breaks."""
    pr = json.loads(gh("api", "repos/%s/pulls/%d" % (repo, number)))
    reviews = gh_pages("repos/%s/pulls/%d/reviews?per_page=100" % (repo, number))
    files = gh_pages("repos/%s/pulls/%d/files?per_page=100" % (repo, number))
    if len(files) != pr.get("changed_files"):  # the files API stops at 3000
        files = None
    permissions = {login: json.loads(gh("api", "repos/%s/collaborators/%s/permission" % (repo, login)))["permission"]
                   for login in approvers_at_head(pr, reviews)}
    return pr, decide(pr, reviews, permissions, files, land_md, app_login)


def sync(repo: str, number: int, app_login: str, kind: str) -> dict:
    land_md = land_policy(kind)
    pr, codes = check(repo, number, app_login, land_md)
    if not codes:  # read again right before queueing: a change request may have come in meanwhile
        pr, codes = check(repo, number, app_login, land_md)
    head = pr["head"]["sha"]
    if codes and (pr.get("state") != "open" or not ours(codes)):
        return {"pr": number, "head": head, "action": "refused", "codes": codes}
    state = pr_state(repo, number)
    if codes:
        if not state.get("mergeQueueEntry"):
            return {"pr": number, "head": head, "action": "refused", "codes": codes}
        gh("api", "graphql", "-f", "query=" + DEQUEUE, "-f", "id=" + state["id"])
        return {"pr": number, "head": head, "action": "dequeued", "codes": codes}
    if state.get("mergeQueueEntry"):  # GitHub drops an entry whose head moved, so this one is at the head
        return {"pr": number, "head": head, "action": "in_queue", "codes": []}
    waiting = checks_code(state, head)  # the land policy wants the required checks green; any red check blocks
    if waiting:
        return {"pr": number, "head": head, "action": "waiting", "codes": [waiting]}
    gh("api", "graphql", "-f", "query=" + ENQUEUE, "-f", "id=" + state["id"], "-f", "head=" + head)
    return {"pr": number, "head": head, "action": "queued", "codes": []}


def pr_number(repo: str, pr: Any) -> int:
    """The number of a pull request of the repository, from a positive number or its URL on github.com."""
    if isinstance(pr, int) and not isinstance(pr, bool) and pr > 0:
        return pr
    found = re.fullmatch(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/([1-9][0-9]*)", pr) if isinstance(pr, str) else None
    if not found or found.group(1) != repo:
        raise ValueError("land_queue_sync needs pr as a positive number or the URL of a pull request of repo")
    return int(found.group(2))


def run_action(action: str, data: dict[str, Any]) -> dict[str, Any]:
    if action != "land_queue_sync":
        raise ValueError("Unknown action: " + action)
    repo = data.get("repo")
    if not (isinstance(repo, str) and re.fullmatch(r"[\w.-]+/[\w.-]+", repo)):
        raise ValueError("land_queue_sync needs repo as <owner>/<name>")
    number = pr_number(repo, data.get("pr"))
    app_login = data.get("app_login") if isinstance(data.get("app_login"), str) else ""
    kind = data.get("profile") if isinstance(data.get("profile"), str) else ""
    return sync(repo, number, app_login, kind)
