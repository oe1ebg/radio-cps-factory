"""Keep open factory PRs current with a signed merge of the target branch (issue #290).

This is the only code that merges a target into another PR: the rcf-refresh workflow calls it through rcf.py's main()
(every action that starts with "refresh_"), and tools/rcf_refresh.py calls it for an operator. A PR gets the merge only
when it is open, on a factory run branch, not from a fork, with base target_branch, behind the target by git ancestry,
not checked out by a live run, and every commit of its own carries the automation key's signature. The merge is computed
without a checkout. It is pushed, without force, only when it is clean and the target policy's checks pass on it in a
temporary shared clone. A conflict or a failed check pushes nothing: the PR gets the label factory:conflict and a
comment from a fixed template, and every later refresh leaves it alone until a person removes the label.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analyze  # noqa: E402
import analyze_gates  # noqa: E402
import leakguard  # noqa: E402
import rcf  # noqa: E402

KINDS = {rcf.RUN_BRANCH_PREFIX: "deliver", analyze_gates.RUN_BRANCH_PREFIX: "analyze"}
LABEL_COLOR = "D4A72C"  # tools/labels.json holds the same entry
LABEL_DESCRIPTION = "The factory could not bring this PR up to date; a person must resolve it"
NODE_TIMEOUT_SECONDS = {"refresh": 10800}  # rcf-refresh.yaml
REFRESH_PR_SECONDS = 600  # what one PR may take besides its checks: clone, sign, label and push
ITEMS_SHOWN = 100
ACTIONS = ("refresh_run",)


class refresh_lock:
    """One refresh of a repository at a time, for every caller: Archon's resource covers only workflow runs. Never
    waits; the kernel releases the lock when the holder dies."""
    def __init__(self, cwd: Path):
        common = Path(rcf.git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
        digest = hashlib.sha256(str(common).encode()).hexdigest()[:16]
        self.path = rcf.archon_home() / "radio-cps-factory" / "locks" / ("refresh-" + digest + ".lock")

    def __enter__(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.path, "w")
        return rcf.wait_for_flock(self.handle, 0, 0)

    def __exit__(self, *exc: Any) -> None:
        self.handle.close()


def live_branches(cwd: Path) -> set[str]:
    """The branches that a live run has checked out. Such a run builds on its checkout and pushes to its PR itself: a
    merge pushed under it would make that push fail (issue #210)."""
    live = rcf.live_run_paths(cwd)
    branches, path = set(), None
    for line in rcf.git(cwd, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):]).resolve()
        elif line.startswith("branch refs/heads/") and path in live:
            branches.add(line[len("branch refs/heads/"):])
    return branches


def kind_commands(policy: dict[str, Any], kind: str, cwd: Path) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """The repository's checks for one kind of result PR, and the variables they get. A delivery PR runs the policy's
    checks; never an oracle check, a generate, QA or radio command, which need oracle copies or devices. An analysis PR
    runs analyze.checks and the coverage check with the data folder, as rcf-analyze does."""
    if kind == "deliver":
        return rcf.validate_policy(copy.deepcopy(policy))["checks"], {}
    analyze.validate_analyze(copy.deepcopy(policy))
    settings = policy["analyze"]
    folder = analyze_gates.data_folder(settings["data_env"], os.environ, cwd)
    return ([*settings["checks"], {**settings["coverage"], "id": "coverage", "coverage": True}],
            {settings["data_env"]: str(folder)})


def conflict_comment(target_branch: str, problem: str, items: list[str], policy: dict[str, Any]) -> str:
    """The comment on a PR the factory cannot bring up to date: fixed text, and the conflicting paths (problem
    "conflict") or the failed check ids (problem "checks"). An item the leak filter flags is withheld, never redacted.
    When the filter cannot run, or still flags the whole text, no name is posted at all."""
    what, heading = (("merging `" + target_branch + "` into this branch conflicts", "Conflicting files")
                     if problem == "conflict" else
                     ("checks fail on the merge of `" + target_branch + "` into this branch", "Failed checks"))
    after = ("Nothing was pushed. Resolve this on the branch, then remove the label `" + rcf.CONFLICT_LABEL + "`. The "
             "factory refreshes only a branch whose own commits carry its signature, so it leaves a branch with a commit of "
             "yours alone.")
    bare = "The factory could not bring this PR up to date.\n\n" + after

    def strings(key: str) -> list[str]:
        value = policy.get(key)
        return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []
    try:
        terms = leakguard.deny_terms(rcf.deny_envs(policy))
        allow, literals = strings("leak_allow"), strings("leak_allow_literals")
        shown, withheld, reasons = [], 0, set()
        for item in items:
            found = leakguard.scan_outbound({"item": item}, terms, allow, literals)
            if found:
                withheld += 1
                reasons.update(found[0]["reasons"])
            else:
                shown.append(item if item.isprintable() else json.dumps(item))
        lines = ["The factory could not bring this PR up to date: " + what + "."]
        if shown:
            # An indented block: nothing in a file name renders as markdown or mentions anybody.
            lines += ["", heading + ":", ""] + ["    " + item for item in shown[:ITEMS_SHOWN]]
        if len(shown) > ITEMS_SHOWN:
            lines += ["", str(len(shown) - ITEMS_SHOWN) + " more are not listed."]
        if withheld:
            lines += ["", str(withheld) + " more withheld by the leak filter (reasons: " + ", ".join(sorted(reasons)) + ")."]
        body = "\n".join(lines + ["", after])
        return bare if leakguard.scan_outbound({"body": body}, terms, allow, literals) else body
    except (ValueError, TypeError, KeyError, AttributeError, OSError):
        return bare


class Refresh:
    """One pass over the open factory PRs of one repository. run() never raises: problems go into errors."""

    def __init__(self, cwd: Path, apply: bool, deadline: float | None, logs: Path | None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic):
        self.cwd, self.apply, self.deadline, self.logs = cwd, apply, deadline, logs
        self.sleep, self.clock = sleep, clock
        self.pushed_drafts: dict[str, str] = {}  # PR url: the commit pushed after this refresh put the PR back to draft
        self.space = "refs/rcf-refresh/" + uuid.uuid4().hex  # the fetched refs; removed again by cleanup()
        self.clones: list[Path] = []
        self.queue_read = False
        self.queue: bool | None = None
        self.found: dict[str, Any] = {
            "target": None, "opted_in": True, "locked": False, "candidates": [], "refreshed": [], "conflicts": [],
            "check_failures": [], "labelled": [], "skipped": [], "queued": [], "deferred": [], "drafted": [],
            "readied": [], "waiting": [], "draft_errors": [], "errors": []}

    def error(self, text: str) -> None:
        self.found["errors"].append(text)

    def skip(self, url: str, reason: str) -> None:
        self.found["skipped"].append({"pr": url, "reason": reason})

    def run(self, require_opt_in: bool) -> dict[str, Any]:
        try:
            with refresh_lock(self.cwd) as held:
                if not held:
                    self.found["locked"] = True
                    return self.found
                with rcf.cleanup_on_signal(self.cleanup):
                    try:
                        self.refresh(require_opt_in)
                    finally:
                        self.cleanup()
        except (ValueError, OSError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
            self.error("Refreshing open PRs failed: " + str(exc)[:200])
        return self.found

    def cleanup(self) -> None:
        for folder in self.clones:
            if not rcf.remove_tree(folder):
                print("A temporary clone of the refresh could not be removed", file=sys.stderr)
        self.clones.clear()
        for ref in rcf.execute(["git", "for-each-ref", "--format=%(refname)", self.space], self.cwd)["stdout"].split():
            rcf.execute(["git", "update-ref", "-d", ref], self.cwd)

    def fetch(self, refspecs: list[str]) -> None:
        fetched = rcf.forge_execute(["git", "fetch", "--quiet", "--no-tags", self.remote, *refspecs], self.cwd,
                                    timeout=300, host=self.host)
        if fetched["exit_code"] != 0:
            raise ValueError("Fetching from " + self.remote + " failed: " + fetched["stderr"].strip()[:200])

    def read_target(self) -> None:
        """Fetch the target and read the policy of that exact commit: neither a PR branch nor an old checkout decides
        what runs. The checkout's copy of the policy only names the target, as in preflight."""
        _, self.remote, self.branch = rcf.checkout_target(self.cwd)
        self.found["target"] = self.branch
        self.host, problem = rcf.forge_remote_problem(self.cwd, self.remote)
        if problem:
            raise ValueError(problem + "; nothing was pushed")
        self.fetch(["+refs/heads/" + self.branch + ":" + self.space + "/target"])
        self.target = rcf.git(self.cwd, "rev-parse", self.space + "/target")
        try:
            self.policy, _ = rcf.load_policy(rcf.commit_reader(self.cwd, self.target))
        except rcf.PolicyRefused as exc:
            raise ValueError(exc.code + ": " + str(exc) + " on " + self.branch) from None

    def open_prs(self) -> list[dict[str, Any]]:
        listed = rcf.forge_execute(["gh", "pr", "list", "--state", "open", "--base", self.branch, "--limit", "100",
                                    "--json", "number,url,headRefName,headRefOid,isCrossRepository,isDraft,labels,"
                                    "mergeable,mergeStateStatus",
                                    *rcf.gh_repo(self.cwd, self.remote)],
                                   self.cwd, timeout=120)
        try:
            prs = json.loads(listed["stdout"]) if listed["exit_code"] == 0 else None
        except ValueError:
            prs = None
        if not isinstance(prs, list):
            raise ValueError("Open PRs could not be listed: " + listed["stderr"].strip()[:200])
        mine = []
        for pr in prs:
            if not (isinstance(pr, dict) and pr.get("isCrossRepository") is False and isinstance(pr.get("number"), int)):
                continue
            head = str(pr.get("headRefName", ""))
            if not re.fullmatch(r"[A-Za-z0-9._/-]+", head) or ".." in head or not head.startswith(tuple(KINDS)):
                continue
            if any(label.get("name") == rcf.CONFLICT_LABEL for label in pr.get("labels") or []):
                self.skip(str(pr.get("url")), "labelled")
                continue
            mine.append(pr)
        return sorted(mine, key=lambda p: p["number"])

    def read_identity(self) -> None:
        """Preflight's checks of the identity. Without them a key that cannot verify would make every branch look
        foreign, and the refresh would report success."""
        try:
            public = rcf.Gates.identity()
            rcf.Gates.prove_signing()
            private = rcf.read_identity(os.environ["FACTORY_SIGNING_CONFIG"])["private_key"]
            self.key = str(Path(private).expanduser().resolve())
            self.allowed = public["allowed_signers"]
            self.who = ["-c", "user.name=" + public["name"], "-c", "user.email=" + public["email"]]
            self.fingerprint = rcf.key_fingerprint(public["public_key"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # Only the gate's own ValueError texts name no path of the identity.
            reason = str(exc) if type(exc) is ValueError else "it cannot be read"
            raise ValueError("The automation identity cannot be used (" + reason + "); nothing was pushed") from None

    def refresh(self, require_opt_in: bool) -> None:
        self.read_target()
        if require_opt_in and self.policy.get("refresh_prs") is not True:
            self.found["opted_in"] = False
            return
        prs = self.open_prs()
        if not prs:
            return
        self.read_identity()
        if self.apply:
            # Before the first write of any kind, labels and pushes too (issue #201).
            rcf.check_forge_actor(self.cwd, rcf.forge_repository(self.cwd, self.remote))
        live = live_branches(self.cwd)
        for pr in prs:
            try:
                self.one(pr, live)
            except (ValueError, OSError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
                self.error("PR #" + str(pr["number"]) + ": " + str(exc)[:200])
        self.ready_drafted()

    def ready_drafted(self) -> None:
        """Issue #423: wait for the checks of the PRs this refresh put back to draft and pushed, all under one deadline
        of ci_wait_seconds that never passes the refresh's own, and mark ready each one that pr_ready calls green on
        the pushed commit. Any other PR stays a draft, and waiting says why. Nothing here fails the run."""
        if not self.pushed_drafts:
            return
        wait = self.policy.get("ci_wait_seconds", rcf.CI_WAIT_DEFAULT)
        if self.deadline is not None:
            wait = max(0, min(wait, self.deadline - time.monotonic()))
        results = rcf.wait_for_ready(self.cwd, self.pushed_drafts, self.branch, self.policy.get("ci_checks", True),
                                     wait, self.clock, self.sleep)
        for url, (current, verdict) in results.items():
            if not verdict["ready"]:
                self.found["waiting"].append({"pr": url, "state": verdict["state"], "reasons": verdict["reasons"],
                                              "failed": verdict["failed"][:rcf.CI_NAMES_SHOWN],
                                              "unfinished": verdict["unfinished"][:rcf.CI_NAMES_SHOWN]})
            elif (current or {}).get("isDraft") is not False:  # a person may have marked it ready meanwhile
                try:
                    rcf.set_pr_draft(self.cwd, rcf.pr_ref_from_url(self.cwd, url), False)
                    self.found["readied"].append(url)
                except ValueError as exc:
                    self.found["draft_errors"].append("PR " + url + " could not be marked ready: " + str(exc)[:200])

    def merge_queued(self) -> bool:
        """Issue #191: with a merge queue on the target, a PR that merges cleanly is the queue's when GitHub also
        reports it mergeable (issue #402)."""
        if not self.queue_read:
            self.queue_read, self.queue = True, rcf.merge_queue(self.cwd, self.remote, self.branch)
            if self.queue is None:
                self.error("The rules of " + self.branch + " could not be read; PRs that are only behind are refreshed "
                           "as without a merge queue")
        return bool(self.queue)

    def one(self, pr: dict[str, Any], live: set[str]) -> None:
        url, number = str(pr.get("url")), str(pr["number"])
        # One fetch per PR: a branch deleted since the list must not stop the others.
        self.fetch(["+refs/heads/" + pr["headRefName"] + ":" + self.space + "/" + number])
        head = rcf.git(self.cwd, "rev-parse", self.space + "/" + number)
        if head != pr.get("headRefOid"):
            raise ValueError("changed while it was checked; left as it is")
        if rcf.execute(["git", "merge-base", "--is-ancestor", self.target, head], self.cwd)["exit_code"] == 0:
            return
        if pr["headRefName"] in live:
            return self.skip(url, "live-run")
        if rcf.unsigned_commits(self.cwd, self.allowed, self.fingerprint, head, "^" + self.target):
            return self.skip(url, "foreign-commits")
        # The branch is the first parent, as in the gate's own merge, so own_files computes the same tree again.
        merged = rcf.execute(["git", "--attr-source=" + self.target, "merge-tree", "--write-tree", "--name-only",
                              "--no-messages", "-z", head, self.target], self.cwd)
        tree, *conflicted = merged["stdout"].split("\0")
        if merged["exit_code"] == 1:
            files = sorted(x for x in conflicted if x)
            self.found["conflicts"].append({"pr": url, "files": files})
            return self.mark(url, "conflict", files)
        if merged["exit_code"] != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", tree):
            raise ValueError("git merge-tree failed")
        if self.merge_queued():
            merge = rcf.github_mergeable(pr)
            if merge == "mergeable":
                self.found["queued"].append(url)
                return
            if merge != "conflict":
                return self.skip(url, merge)
            # Clean in git only through the target's merge drivers: the queue cannot take it, so it is merged here.
        if not self.apply:
            self.found["candidates"].append(url)
            return
        kind = next(k for prefix, k in KINDS.items() if pr["headRefName"].startswith(prefix))
        items, env = kind_commands(self.policy, kind, self.cwd)
        seconds = sum(item.get("timeout_seconds", 300) for item in items) + REFRESH_PR_SECONDS
        if self.deadline is not None and time.monotonic() + seconds > self.deadline:
            self.found["deferred"].append(url)
            return
        self.found["candidates"].append(url)
        commit = self.signed_merge(head, tree)
        failed = self.failed_checks(commit, items, env, number)
        if failed:
            self.found["check_failures"].append({"pr": url, "checks": failed})
            return self.mark(url, "checks", failed)
        self.push(pr, head, commit)

    def signed_merge(self, head: str, tree: str) -> str:
        made = rcf.execute(["git", *self.who, "-c", "gpg.format=ssh", "-c", "gpg.ssh.program=ssh-keygen", "-c",
                            "user.signingkey=" + self.key, "commit-tree", "-S", "-p", head, "-p", self.target, "-m",
                            "chore: merge " + self.branch + " into the candidate", tree], self.cwd)
        commit = made["stdout"].strip()
        if made["exit_code"] != 0 or rcf.execute(["git", "-c", "gpg.ssh.allowedSignersFile=" + self.allowed,
                                                  "verify-commit", commit], self.cwd)["exit_code"] != 0:
            raise ValueError("the merge commit could not be signed and verified")
        return commit

    def failed_checks(self, commit: str, items: list[dict[str, Any]], env: dict[str, str], number: str) -> list[str]:
        """Run the checks on the merge commit in a shared clone outside every project (not a worktree: the repository
        records nothing), under the gate's isolation and without the factory's secrets. Returns the failed ids."""
        holder = Path(tempfile.mkdtemp(prefix="rcf-refresh-"))
        self.clones.append(holder)
        clone = holder / "repo"
        common = rcf.git(self.cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
        rcf.git(self.cwd, "clone", "--quiet", "--shared", "--no-checkout", common, str(clone))
        rcf.git(clone, "checkout", "--quiet", "--detach", commit)
        failed = []
        limits = rcf.check_limits(self.policy)
        for item in items:
            rcf.safe_argv(item["argv"])
            result = rcf.execute(item["argv"], clone, item.get("timeout_seconds", 300), env={**limits["env"], **env},
                                 isolate=self.policy.get("allow_device_access") is not True,
                                 secrets=rcf.secrets_for(self.policy, cwd=self.cwd), nice=limits["nice"])
            if self.logs:
                log = self.logs / number / (item["id"] + ".log")
                log.parent.mkdir(parents=True, exist_ok=True)
                rcf.write_command_log(log, result["argv"], result["stdout"], result["stderr"])
            passed = (analyze_gates.coverage_counts(result) is not None if item.get("coverage")
                      else result["exit_code"] == 0)
            if not passed:
                failed.append(item["id"])
        rcf.remove_tree(holder)
        return failed

    def push(self, pr: dict[str, Any], head: str, commit: str) -> None:
        url, ref = str(pr.get("url")), "refs/heads/" + pr["headRefName"]
        # The checks can take long. A push to a branch that was deleted since (its PR merged) would create it again,
        # and a run that started since owns its branch now.
        remote = rcf.forge_execute(["git", "ls-remote", self.remote, ref], self.cwd, timeout=120, host=self.host)
        if remote["exit_code"] != 0:
            raise ValueError("the branch could not be read before the push: " + remote["stderr"].strip()[:200])
        if remote["stdout"].split()[:1] != [head]:
            return self.skip(url, "changed")
        if pr["headRefName"] in live_branches(self.cwd):
            return self.skip(url, "live-run")
        drafted = ""  # the PR was put back to draft by this call
        if pr.get("isDraft") is False and pr["headRefName"].startswith(rcf.RUN_BRANCH_PREFIX):
            # A push starts the checks again, so a ready delivery PR goes back to draft first; ready_drafted marks it
            # ready again once they pass (issues #203, #423). Only delivery PRs: the ready rule admits an analysis
            # branch only in its own run's ready node (publication_ready), so an analysis PR that went back to draft
            # would stay one. A failure here is recorded and never blocks the merge.
            try:
                rcf.set_pr_draft(self.cwd, rcf.pr_ref_from_url(self.cwd, url), True)
                self.found["drafted"].append(url)
                drafted = " (the PR was put back to draft)"
            except ValueError as exc:
                self.found["draft_errors"].append("PR #" + str(pr["number"]) + " could not be put back to draft: "
                                                  + str(exc)[:200])
        pushed = rcf.forge_execute(["git", "push", "--quiet", self.remote, commit + ":" + ref], self.cwd, timeout=300,
                                   host=self.host)
        if pushed["exit_code"] != 0:
            raise ValueError("push failed" + drafted + ": " + pushed["stderr"].strip()[:200])
        self.found["refreshed"].append(url)
        if drafted:
            self.pushed_drafts[url] = commit

    def mark(self, url: str, problem: str, items: list[str]) -> None:
        """Label the PR and comment once. The label comes first: it is what stops the next refresh from commenting
        again, so without it nothing is posted."""
        if not self.apply:
            return
        add = ["gh", "pr", "edit", url, "--add-label", rcf.CONFLICT_LABEL]
        added = rcf.forge_execute(add, self.cwd, timeout=120)
        if added["exit_code"] != 0:
            # The repository may not have the label yet. No --force: an existing label keeps its colour.
            rcf.forge_execute(["gh", "label", "create", rcf.CONFLICT_LABEL, "--color", LABEL_COLOR, "--description",
                               LABEL_DESCRIPTION, *rcf.gh_repo(self.cwd, self.remote)], self.cwd, timeout=120)
            added = rcf.forge_execute(add, self.cwd, timeout=120)
        if added["exit_code"] != 0:
            raise ValueError("the label " + rcf.CONFLICT_LABEL + " could not be added: " + added["stderr"].strip()[:200])
        self.found["labelled"].append(url)
        marker = "<!-- rcf-refresh " + self.target + " -->"  # a newer target gets a comment of its own
        try:
            ref = rcf.pr_ref_from_url(self.cwd, url)
            rcf.forge_call(self.cwd, ref["repo"], "comment.upsert", {
                "ref": ref, "marker": marker,
                "body": marker + "\n\n" + conflict_comment(self.branch, problem, items, self.policy)})
        except ValueError as exc:
            raise ValueError("labelled, but the comment could not be posted: " + str(exc)[:200]) from None


def refresh_prs(cwd: Path, apply: bool = True, require_opt_in: bool = False, deadline: float | None = None,
                logs: Path | None = None, sleep: Callable[[float], None] = time.sleep,
                clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """Refresh the open factory PRs of the repository at cwd. apply=False changes nothing and lists what would happen,
    without running a check. require_opt_in: only when the target's policy sets refresh_prs. deadline: time.monotonic()
    by which the caller must be done; a PR whose checks may not fit is left for the next refresh. logs: where the output
    of each check goes. sleep and clock: how the wait for the checks of a pushed PR passes time. Never raises."""
    return Refresh(cwd, apply, deadline, logs, sleep, clock).run(require_opt_in)


def refresh_metrics(found: dict[str, Any]) -> list[dict[str, Any]]:
    """The metric records of a refresh that ran: none when the project has not opted in or another refresh holds the lock."""
    if not found["opted_in"] or found["locked"]:
        return []
    return rcf.metric_records({"rcf.refresh_runs": 1, **{"rcf.refresh_prs_" + key: len(found[key])
                                                         for key in ("refreshed", "labelled", "deferred")}})


def run_action(action: str, data: dict[str, Any]) -> dict[str, Any]:
    """The gate of the rcf-refresh workflow. The full result is the run's refresh.json; an error fails the run."""
    if action not in ACTIONS:
        raise ValueError("Unknown action: " + action)
    deadline = time.monotonic() + NODE_TIMEOUT_SECONDS["refresh"] - rcf.GATE_MARGIN_SECONDS
    cwd = Path(rcf.git(Path.cwd(), "rev-parse", "--show-toplevel"))
    artifacts = Path(os.environ["ARTIFACTS_DIR"])
    found = refresh_prs(cwd, require_opt_in=True, deadline=deadline, logs=artifacts / "refresh")
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "refresh.json").write_text(json.dumps(found, indent=2), encoding="utf-8")
    if found["errors"]:
        raise ValueError("The refresh had " + str(len(found["errors"])) + " errors: " + "; ".join(found["errors"][:5]))
    return {"opted_in": found["opted_in"], "locked": found["locked"],
            **{key: len(found[key]) for key in ("refreshed", "readied", "waiting", "labelled", "skipped", "queued",
                                                "deferred", "errors")},
            "metrics": refresh_metrics(found)}
