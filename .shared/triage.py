"""Gate actions of the rcf-triage workflow: route one issue with the label factory:triage to rcf-deliver, rcf-bench or
rcf-analyze, or to the owner (docs/intake.md).

rcf.py's main() hands every action that starts with "triage_" to run_action. The intake gate (.shared/intake.py) reads
the issue. The classifier agent proposes a route, a reason code and the paths the change would touch; the route gate
decides. Its output is the run's outcome, and the pack's run_ended bindings start the next workflow from it. Nothing an
agent writes reaches the issue: the comment holds the route and the fixed text of the reason code from the tables below.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import intake  # noqa: E402
import rcf  # noqa: E402

WORKFLOW = "triage"
OWNER = "owner"
ROUTES = ("deliver", "bench", "analyze", OWNER)  # the run's outcomes; returns.outcome of rcf-triage.yaml
# The reason codes the classifier may return, each with the route it belongs to. A pair outside this table does not
# parse as an answer.
AGENT_REASONS = {
    "clear_change": "deliver",
    "needs_capture": "bench",
    "needs_analysis": "analyze",
    "unclear": OWNER,
    "several_workflows": OWNER,
    "not_factory_work": OWNER,
}
# The gate's own codes, all with the route owner.
POLICY_REASON = "no_policy_for_route"  # the policy does not allow the proposed route
PROTECTED_REASON = "protected_path"  # a proposed path overlaps the policy's protected_paths
PATHS_REASON = "paths_unreadable"  # the proposed paths or the policy's protected_paths cannot be read
CLASSIFIER_REASON = "classifier_failed"  # the classify node failed; the classify-failed gate, never the route gate
UNREADABLE_REASON = "policy_unreadable"  # the policy on the target branch cannot be read: no fetch or no branch
# Each code a refused policy can carry is its own reason: the owner sees why the policy is refused.
POLICY_REFUSED = rcf.POLICY_REFUSED_CODES
GATE_REASONS = (POLICY_REASON, PROTECTED_REASON, PATHS_REASON, UNREADABLE_REASON, *POLICY_REFUSED, CLASSIFIER_REASON)
UNCLEAR = "unclear"  # also the gate's code for an answer that does not parse
ANSWER_KEYS = {"route", "reason", "affected_paths"}
# The one table of reason texts. The comment on the issue holds the text of the code, never the agent's words.
REASON_TEXT = {
    "clear_change": "The issue describes a change to the software that the delivery workflow can build.",
    "needs_capture": "The issue needs new captures or measurements on the bench.",
    "needs_analysis": "The issue asks a question that analysis of the vendor material answers.",
    "unclear": "Triage could not tell which workflow the issue needs.",
    "several_workflows": "The issue needs more than one workflow. Split it into one issue per workflow.",
    "not_factory_work": "The issue is not work for the factory.",
    POLICY_REASON: "The policy of this repository does not allow the workflow that the issue needs.",
    PROTECTED_REASON: "The change would touch a protected path of this repository, which only the owner may change.",
    PATHS_REASON: "Triage could not read which paths the change would touch, or the protected paths of the policy.",
    UNREADABLE_REASON: "Triage could not read the policy of this repository on its target branch.",
    "policy_missing": "The target branch of this repository has no policy: neither the descriptor nor the old policy file.",
    "policy_two_sources": "The target branch of this repository has both the descriptor and the old policy file. Keep one.",
    "descriptor_invalid": "The policy on the target branch of this repository is not valid.",
    "profile_unknown": "The descriptor on the target branch of this repository names a profile that this pack cannot use.",
    "descriptor_leak": "The policy on the target branch of this repository holds text that the leak filter withholds.",
    "descriptor_unscannable": "The leak filter could not scan the policy on the target branch of this repository.",
    CLASSIFIER_REASON: "The triage agent returned no valid answer.",
}
REASONS = tuple(code for code in REASON_TEXT if code != CLASSIFIER_REASON)  # the route gate's reason enum
OWNER_STEP = ("Next step: add factory:deliver, factory:bench or factory:analyze, or edit the issue, then remove and add "
              + intake.TRIAGE_LABEL + ".")
ACTIONS = ("triage_request", "triage_routes", "triage_route", "triage_classify_failed")


def allowed_routes(policy: Any) -> list[str]:
    """The routes the policy allows. Each route uses the policy loader of its own workflow, so a route is allowed only
    when that workflow's preflight would take the policy: deliver with the delivery keys (rcf.validate_policy:
    schema_version, checks, qa_allowed_executables), bench with a valid bench key (bench.validate_bench), analyze with a
    valid analyze key (analyze.validate_analyze). A policy that is missing or not an object allows none."""
    if not isinstance(policy, dict):
        return []
    import analyze
    import bench
    import rcf
    found = []
    tests = (("deliver", lambda: rcf.validate_policy(copy.deepcopy(policy))),
             ("bench", lambda: bench.validate_bench(copy.deepcopy(policy["bench"]))),
             ("analyze", lambda: analyze.validate_analyze(copy.deepcopy(policy), rcf.matches, rcf.validate_commands, rcf.safe_argv, rcf.plain_relative)))
    for route, test in tests:
        if route != "deliver" and route not in policy:
            continue
        try:
            test()
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
        found.append(route)
    return found


def read_policy(cwd: Path) -> tuple[Any, str | None]:
    """The project policy on the fetched target branch (rcf.fetched_target, rcf.commit_reader), never the checkout's
    working tree, and None. When it cannot be read: None and the reason code, the PolicyRefused code or policy_unreadable."""
    import rcf
    def fetch(remote: str, branch: str, ref: str) -> dict[str, Any]:
        return rcf.forge_execute(["git", "fetch", "--no-tags", remote, "+refs/heads/" + branch + ":" + ref], cwd, 120)
    try:
        _, _, _, commit = rcf.fetched_target(cwd, fetch)
        return rcf.load_policy(rcf.commit_reader(cwd, commit))[0], None
    except rcf.PolicyRefused as exc:
        return None, exc.code
    except (OSError, ValueError):
        return None, UNREADABLE_REASON


def protected_paths(policy: Any) -> list[str] | None:
    """The policy's protected_paths (none when the key is absent), or None when they cannot be read."""
    if not isinstance(policy, dict):
        return None
    value = policy.get("protected_paths", [])
    if not isinstance(value, list) or any(not isinstance(p, str) or not p for p in value):
        return None
    return value


def decide(classification: Any, allowed: list[str], protected: list[str] | None, refused: str | None = None) -> dict[str, Any]:
    """The route gate. A policy that cannot be read (refused is its reason code) becomes owner with that code, whatever
    the agent proposed. An answer that does not parse becomes owner with unclear; a route the policy does not allow
    becomes owner with no_policy_for_route. A route other than owner then needs readable paths that miss the protected
    paths: a proposed path that is not a relative path or glob, or protected paths that cannot be read, become owner
    with paths_unreadable, and an overlap becomes owner with protected_path. Otherwise the route stays."""
    import rcf
    if refused is not None:
        return {"route": OWNER, "reason": refused, "allowed": []}
    if isinstance(classification, str):
        try:
            classification = json.loads(classification)
        except ValueError:
            classification = None
    route = classification.get("route") if isinstance(classification, dict) else None
    reason = classification.get("reason") if isinstance(classification, dict) else None
    if (not isinstance(classification, dict) or set(classification) != ANSWER_KEYS
            or not isinstance(route, str) or not isinstance(reason, str) or AGENT_REASONS.get(reason) != route):
        return {"route": OWNER, "reason": UNCLEAR, "allowed": list(allowed)}
    if route != OWNER and route not in allowed:
        return {"route": OWNER, "reason": POLICY_REASON, "allowed": list(allowed)}
    paths = classification["affected_paths"]
    if route != OWNER:
        if protected is None or not isinstance(paths, list) or not all(rcf.plain_relative(p) for p in paths):
            return {"route": OWNER, "reason": PATHS_REASON, "allowed": list(allowed)}
        if rcf.overlapping(paths, protected):
            return {"route": OWNER, "reason": PROTECTED_REASON, "allowed": list(allowed)}
    return {"route": route, "reason": reason, "allowed": list(allowed)}


def comment_text(run_id: str, route: Any, reason: Any) -> str:
    """The triaged comment: the route and the fixed text of the reason code, and for owner the next step. A route or
    a reason that the gate cannot return is refused."""
    if route not in ROUTES or reason not in REASON_TEXT or (reason in AGENT_REASONS and AGENT_REASONS[reason] != route) \
            or (reason in GATE_REASONS and route != OWNER):
        raise ValueError("Not a triage result")
    head = "rcf-triage run " + run_id + " "
    if route == OWNER:
        return head + "needs an owner decision for this issue.\n\nReason: " + REASON_TEXT[reason] + "\n\n" + OWNER_STEP
    return head + "routed this issue to rcf-" + route + ".\n\nReason: " + REASON_TEXT[reason] + "\n\nrcf-" + route + " starts next."


class TriageGates:
    def __init__(self, cwd: Path | None = None):
        self._cwd = cwd

    @property
    def cwd(self) -> Path:
        if self._cwd is None:
            import rcf
            self._cwd = Path(rcf.git(Path.cwd(), "rev-parse", "--show-toplevel"))
        return self._cwd

    def triage_request(self, data: dict[str, Any]) -> dict[str, Any]:
        """The request of the run, from the issue only: a triage run without an issue has nothing to route."""
        if intake.issue_number(data.get("issue")) is None:
            raise intake.refuse("issue_invalid")
        return intake.request(data, WORKFLOW, self.cwd)

    def triage_routes(self, data: dict[str, Any]) -> dict[str, Any]:
        """The routes the policy on the target branch allows, for the classifier's prompt. The route gate reads the policy again itself."""
        allowed = allowed_routes(read_policy(self.cwd)[0])
        return {"routes": ", ".join(allowed) if allowed else "none", "count": len(allowed)}

    def triage_route(self, data: dict[str, Any]) -> dict[str, Any]:
        policy, refused = read_policy(self.cwd)
        import rcf
        out = decide(data.get("classification"), allowed_routes(policy), protected_paths(policy), refused)
        return {**out, **rcf.metric_output("rcf-triage", out["route"], {
            "rcf.triage_routed": 1, **{"rcf.triage_to_" + r: int(out["route"] == r) for r in ROUTES}})}

    def triage_classify_failed(self, data: dict[str, Any]) -> dict[str, Any]:
        """Whether the classify node failed, from Archon's node outcomes. Archon refuses to pass a failed node's output
        on, so this gate reads only its state; its node runs after routes and classify settle."""
        import rcf
        return {"failed": any(n.get("node_id") == "classify" and n.get("state") == "failed" for n in rcf.node_outcomes())}


def run_action(action: str, data: dict[str, Any]) -> dict[str, Any]:
    if action not in ACTIONS:
        raise ValueError("Unknown action: " + action)
    return getattr(TriageGates(), action)(data)
