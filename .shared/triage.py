"""Gate actions of the rcf-triage workflow: route one issue with the label archon-triage to rcf-deliver, rcf-bench or
rcf-analyze, or to the owner (docs/intake.md).

rcf.py's main() hands every action that starts with "triage_" to run_action. The intake gate (.shared/intake.py) reads
the issue. The classifier agent proposes a route and a reason code; the route gate decides. Its output is the run's
outcome, and the pack's run_ended bindings start the next workflow from it. Nothing an agent writes reaches the issue:
the comment holds the route and the fixed text of the reason code from the tables below.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import intake  # noqa: E402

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
POLICY_REASON = "no_policy_for_route"  # the gate's own code: the policy does not allow the proposed route
UNCLEAR = "unclear"  # also the gate's code for an answer that does not parse
# The one table of reason texts. The comment on the issue holds the text of the code, never the agent's words.
REASON_TEXT = {
    "clear_change": "The issue describes a change to the software that the delivery workflow can build.",
    "needs_capture": "The issue needs new captures or measurements on the bench.",
    "needs_analysis": "The issue asks a question that analysis of the vendor material answers.",
    "unclear": "Triage could not tell which workflow the issue needs.",
    "several_workflows": "The issue needs more than one workflow. Split it into one issue per workflow.",
    "not_factory_work": "The issue is not work for the factory.",
    POLICY_REASON: "The policy of this repository does not allow the workflow that the issue needs.",
}
REASONS = tuple(REASON_TEXT)  # the route gate's reason enum
OWNER_STEP = ("Next step: add factory:deliver, factory:bench or factory:analyze, or edit the issue, then remove and add "
              + intake.TRIAGE_LABEL + ".")
ACTIONS = ("triage_request", "triage_routes", "triage_route")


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
             ("analyze", lambda: analyze.validate_analyze(copy.deepcopy(policy), rcf.matches, rcf.validate_commands, rcf.safe_argv)))
    for route, test in tests:
        if route != "deliver" and route not in policy:
            continue
        try:
            test()
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
        found.append(route)
    return found


def read_policy(cwd: Path) -> Any:
    """The checkout's policy file (.archon/radio-cps-factory.json) as JSON, or None when it is missing or not JSON."""
    import rcf
    try:
        return json.loads((cwd / rcf.POLICY_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def decide(classification: Any, allowed: list[str]) -> dict[str, Any]:
    """The route gate. An allowed route stays; a route the policy does not allow becomes owner with
    no_policy_for_route; an answer that does not parse becomes owner with unclear."""
    if isinstance(classification, str):
        try:
            classification = json.loads(classification)
        except ValueError:
            classification = None
    route = classification.get("route") if isinstance(classification, dict) else None
    reason = classification.get("reason") if isinstance(classification, dict) else None
    if (not isinstance(classification, dict) or set(classification) != {"route", "reason"}
            or not isinstance(route, str) or not isinstance(reason, str) or AGENT_REASONS.get(reason) != route):
        return {"route": OWNER, "reason": UNCLEAR, "allowed": list(allowed)}
    if route != OWNER and route not in allowed:
        return {"route": OWNER, "reason": POLICY_REASON, "allowed": list(allowed)}
    return {"route": route, "reason": reason, "allowed": list(allowed)}


def comment_text(run_id: str, route: Any, reason: Any) -> str:
    """The triaged comment: the route and the fixed text of the reason code, and for owner the next step. A route or
    a reason that the gate cannot return is refused."""
    if route not in ROUTES or reason not in REASON_TEXT or (reason in AGENT_REASONS and AGENT_REASONS[reason] != route) \
            or (reason == POLICY_REASON and route != OWNER):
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
        """The routes the policy allows, for the classifier's prompt. The route gate reads the policy again itself."""
        allowed = allowed_routes(read_policy(self.cwd))
        return {"routes": ", ".join(allowed) if allowed else "none", "count": len(allowed)}

    def triage_route(self, data: dict[str, Any]) -> dict[str, Any]:
        return decide(data.get("classification"), allowed_routes(read_policy(self.cwd)))


def run_action(action: str, data: dict[str, Any]) -> dict[str, Any]:
    if action not in ACTIONS:
        raise ValueError("Unknown action: " + action)
    return getattr(TriageGates(), action)(data)
