"""Gate actions of the rcf-analyze workflow: one analysis question in an oracle repository (docs/analyze.md).

rcf.py's main() hands every action that starts with "analyze_" to AnalyzeGates. The rules of the policy, the
hypotheses and the manifest are in analyze.py. A bench session runs the gates of rcf-bench (bench_gates.BenchGates),
one instance per analysis loop: its own state document, its own artifacts folder, the approve node inside the loop
and a job number per loop. The run state is the native Archon state document rcf/analyze/<run id>; evidence (the
manifest, the hypotheses, the open questions, check logs, the bench records) is in the run's artifacts. With the
policy's default publication "local" nothing of an analysis run leaves the machine, except what the owner approved with a
bench session: its input files, which go to the bench host and the VM, and for a batch that uses {checkout} the
repository at the session's commit, which goes to the bench host. With "pull-request" the publish gate
pushes the signed result commit and opens a draft PR, after the outbound allowlist (leakguard.compose: the title and
body hold fixed templates, states, counts and observation IDs only) and the outbound leak filter; one
analysis at a time per repository (an open result PR or a live run with the repository's lock stops preflight), or with
the policy's lock "topic" one per scope and question (the lock gate after the survey). publish takes a released lock
back. Node outputs and notices carry states and counts, never radio, vendor or tool-output content.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analyze  # noqa: E402
import ask  # noqa: E402
import bench  # noqa: E402
import bench_gates  # noqa: E402
import intake  # noqa: E402
import leakguard  # noqa: E402
import rcf  # noqa: E402
import ui_workflow  # noqa: E402

STATE_PREFIX = "rcf/analyze/"
LOOP_GROUP = "loops"
PROTOCOL_LANES = ("static", "compare")  # the agent nodes of a loop of a protocol question
LANES = PROTOCOL_LANES + ("ui",)  # every lane node: the ui lane replaces both for a ui-workflow question
APPROVE_NODE = LOOP_GROUP + ".approve"  # the step name Archon records the owner's answer under
LOOPS_MAX = analyze.LIMITS["max_loops"][2]  # max_iterations of the loops group in rcf-analyze.yaml
PLAN_ROUNDS = bench_gates.PLAN_ROUNDS  # max_iterations of the planning loop
VM_WAIT_ITERATIONS = bench_gates.VM_WAIT_ITERATIONS  # max_iterations of the vm-wait loop
REVIEW_GROUP = "review"  # the loop group of result-write and its review
REVIEW_GATE = REVIEW_GROUP + ".review-gate"  # the step of analyze_review_gate itself
# The steps of the group after the review gate: their failure is not one of the review round.
REVIEW_TAIL = tuple(REVIEW_GROUP + "." + n for n in ("review-end", "review-ask", "review-owner", "result-check"))
REVIEW_ROUNDS = 2  # review rounds of one result: one write, and one rewrite for what the review keeps
# max_iterations of the review group: write (REWRITE), rewrite (ASK, the owner's wait), check (REWORK), the rework
# write (ASK, wait), check (final), and one iteration that only sees the decision (done).
RESULT_ITERATIONS = 6
VERIFIERS = 3
# Timeouts of the gate nodes (rcf-analyze.yaml, in seconds). The checks and the coverage check run in preflight
# (coverage), verify and result-check; the bench nodes keep the timeouts of rcf-bench, which plan-check relies on.
# vm-check waits at most poll_seconds (3600) before it reads the job, plus the reads and the margin.
NODE_TIMEOUT_SECONDS = {"preflight": 7200, "verify": 7200, "result-check": 7200, "vm-check": 4500,
                        "vm-start": bench_gates.NODE_TIMEOUT_SECONDS["vm-start"],
                        "dispatch": bench_gates.NODE_TIMEOUT_SECONDS["dispatch"],
                        "collect": bench_gates.NODE_TIMEOUT_SECONDS["collect"],
                        "session-end": bench_gates.NODE_TIMEOUT_SECONDS["finish"],
                        "finish": bench_gates.NODE_TIMEOUT_SECONDS["finish"], "publish": 1200,
                        "ready": rcf.NODE_TIMEOUT_SECONDS["ci"]}
# The rea-container MCP server of the static lane: a config file in the checkout that git does not see. The static
# node names it (mcp:), so only that agent gets the server.
MCP_DIR = ".rcf-analyze"
MCP_FILE = MCP_DIR + "/rea-mcp.json"
MCP_IGNORE = MCP_DIR + "/.gitignore"
MCP_IGNORE_TEXT = "*\n"
REA_SERVER = "rea"
PODMAN_SECONDS = 60
SESSION_FOLDER = "bench-"  # outputs of a session go to <data folder>/bench-<job id>/
DATA_CODES = ("hex_dump", "hex_run", "base64", "hex_bytes", "decimal_bytes")  # raw data in an added line
LANE_TEXT_CODES = leakguard.DIFF_CODES + DATA_CODES  # what a lane's observation and search notes must be free of
# The allow-lists of the ended comment on the issue (intake.end_fields): the result's status words, and the reason
# codes of a REFUSED result, one per rule of the result check (docs/analyze.md) and the leak filter's codes.
END_STATUSES = ("PREFLIGHT", "COMMITTED", "OPEN", "UNCONFIRMED", "REFUSED", "INCOMPLETE", "LOCKED")
PROBLEM_CODES = ("empty", "scope", "test", "facts", "notes", "generated", "new_id")
REFUSED_CODES = (PROBLEM_CODES + ("review",) + leakguard.DIFF_CODES + (leakguard.UNSCANNABLE, "binary", "data_name")
                 + DATA_CODES + ui_workflow.CODES)
# The codes of result-check's static test rules (a test reads the docs, the change has no test, a test names the data
# folder or a data file), which run_check reports while the result is written.
TEST_RULE_CODES = ("test", "data_name")
# The refusal codes the result agent can fix: a first refusal whose every code is one of these gets one rework round
# with a new review (docs/analyze.md, Result gate). Any other code, alone or mixed in, ends the run.
FIXABLE_CODES = ("test", "data_name", "scope", "new_id", "facts")
NO_REWORK = "none: this is no rework round"
REWORK_COPIES = "result/rework/withheld"  # in the run's artifacts: the record of the first refusal, left_out files included
PROBLEMS_MAX = 50
# What leaves the machine from an analysis run goes through the outbound allowlist (leakguard.compose,
# docs/analyze.md, Outbound allowlist): the notices, their labels, and the result PR's title and body.
_n = leakguard.count
NOTICES = {
    "preflight": leakguard.Template("Analysis stopped at preflight: {problems} problems", {"problems": _n()}),
    "intake": leakguard.Template("Analysis intake: {files} files hashed", {"files": _n()}),
    "lock": leakguard.Template("Analysis stopped at the lock"),
    "session": leakguard.Template(
        "Analysis loop {loop}: session {session}, {outputs} outputs taken into the data folder",
        {"loop": _n(), "session": leakguard.code(s.lower() for s in bench_gates.END_STATUSES), "outputs": _n()}),
    "verify": leakguard.Template(
        "Analysis loop {loop}: {candidates} candidates, {open} open, {refused} refused, {downgraded} downgraded; "
        "checks {checks}", {"loop": _n(), "candidates": _n(), "open": _n(), "refused": _n(), "downgraded": _n(),
                            "checks": leakguard.code(("pass", "fail"))}),
    "ui-verify": leakguard.Template("Analysis loop {loop}: {observations} observations, {open} open, {refused} refused",
                                    {"loop": _n(), "observations": _n(), "open": _n(), "refused": _n()}),
    "interrupted-first": leakguard.Template(
        "Loop {loop}: these lanes failed: {lanes}; resume the run to repeat the loop (it does not count toward "
        "max_loops)", {"loop": _n(), "lanes": leakguard.code(LANES, many=True)}),
    "interrupted-twice": leakguard.Template("The lanes of loop {loop} failed twice; the loops end", {"loop": _n()}),
    "settle": leakguard.Template("Analysis loops ended: {candidates} candidates, {open} open questions",
                                 {"candidates": _n(), "open": _n()}),
    "ui-settle": leakguard.Template("Analysis loops ended: {observations} observations, {open} open questions",
                                    {"observations": _n(), "open": _n()}),
    "review": leakguard.Template("Analysis review round {round}: {kept} kept, {notes} notes, {refused} refused",
                                 {"round": _n(), "kept": _n(), "notes": _n(), "refused": _n()}),
    "result-check": leakguard.Template(
        "Analysis result {outcome}: {confirmed} confirmed, {files} files",
        {"outcome": leakguard.code(s.lower() for s in END_STATUSES), "confirmed": _n(), "files": _n()}),
    "result-rework": leakguard.Template("Analysis result sent back once: {codes}",
                                        {"codes": leakguard.code(FIXABLE_CODES, many=True)}),
    "publish-open": leakguard.Template("Analysis result: draft PR #{pr} opened", {"pr": _n()}),
    "publish-open-unnumbered": leakguard.Template("Analysis result: draft PR opened"),
    "publish-refused": leakguard.Template("Analysis result not published"),
    "ready-marked": leakguard.Template("Analysis result: the PR is marked ready"),
    "ready-draft": leakguard.Template("Analysis result: the PR stays a draft ({reasons})",
                                      {"reasons": leakguard.code(rcf.READY_REASONS + ("not-marked",), many=True)}),
    "result": leakguard.Template("Analysis ended: {outcome}",
                                 {"outcome": leakguard.code([s.lower() for s in END_STATUSES] + ["not_published"])}),
}
NOTICE_STAGE = leakguard.code(("preflight", "intake", "lock", "session", "verify", "loop", "settle", "review",
                               "result-check", "publish", "ready", "result"))
NOTICE_STATUS = leakguard.code([s.lower() for s in END_STATUSES + bench_gates.END_STATUSES]
                               + ["not_published", "pr_open", "hashed", "pass", "fail", "interrupted", "write",
                                  "passed", "rewrite", "ask", "rework", "green", "red", "pending",
                                  "unreadable", "skipped"])
TITLE = leakguard.Template("docs: record {candidates} graded findings of an analysis run", {"candidates": _n()})
UI_TITLE = leakguard.Template(ui_workflow.COMMIT_SUBJECT)
_status = leakguard.code(END_STATUSES)
BODY = {
    "intro": leakguard.Template("Result of an rcf-analyze run.\n\n| Field | Value |\n|---|---|"),
    "rows": leakguard.Template(
        "| Status | {status} |\n| Confirmed findings | {confirmed} |\n"
        "| Coverage before | {covered_before}/{total_before} |\n| Coverage after | {covered_after}/{total_after} |\n"
        "| Open questions | {open} |\n| Test files | {tests} |",
        {"status": _status, "confirmed": _n(), "covered_before": _n("-"), "total_before": _n("-"),
         "covered_after": _n("-"), "total_after": _n("-"), "open": _n(), "tests": _n()}),
    "review": leakguard.Template("| Review | rounds: {rounds}, kept: {kept}, notes: {notes}, refused: {refused} |",
                                 {"rounds": _n(), "kept": _n(), "notes": _n(), "refused": _n()}),
    "ui-intro": leakguard.Template(
        "Result of an rcf-analyze run for a UI-workflow question.\n\n| Field | Value |\n|---|---|"),
    "ui-rows": leakguard.Template(
        "| Status | {status} |\n| New observations | {new} |\n| Updated observations | {updated} |\n"
        "| Open observations (grade ?) | {open} |\n| Conflicting entries | {conflicts} |\n",
        {"status": _status, "new": _n(), "updated": _n(), "open": _n(), "conflicts": _n()}),
    "ui-note": leakguard.Template("\nThe observations stay in the result file of this repository; this text holds "
                                  "their IDs, grades, gap kinds and conflicts only."),
    "draft": leakguard.Template("\nThis PR stays a draft; the owner reviews and merges it."),
    "ready": leakguard.Template("\nThe run marks this PR ready when the ready rule allows it; the owner reviews and "
                                "merges it."),
    "fixes": leakguard.Template("\nFixes #{issue}", {"issue": _n()}),
    "refs": leakguard.Template("\nRefs #{issue}", {"issue": _n()}),
}
del _n, _status
# Publication (analyze.publication "pull-request"): the run's branch name starts with this prefix and the
# repository's lock is one native state document. Archon names the branch of a label or CLI run so
# (archon/task-<workflow>-<id>); preflight puts the checkout of a run started through the API on such a branch.
RUN_BRANCH_PREFIX = "archon/task-rcf-analyze-"
LOCK_KEY = "rcf/analyze-lock"
# analyze.lock "topic": one document holds every topic holder, so a take of several scope entries is one
# compare-and-set; and one document per result branch records what its PR's result covers.
TOPIC_LOCK_KEY = "rcf/analyze-topic-lock"
PR_SCOPE_PREFIX = "rcf/analyze-pr-scope/"
PR_SCOPE_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")
TOPIC_RECORD_MAX = 16000  # characters of one run's scope entries; a longer scope takes the repository's lock
LOCK_TRIES = 5  # compare-and-set tries on the topic document, which runs of other topics write too
FETCH_SECONDS = 300
PR_LIST_LIMIT = "200"
OPEN_PR = "An analysis result PR is open (#{}); merge or close it before the next run"
PR_LIST_FAILED = ("The open PRs could not be listed with gh; with publication pull-request an open result PR can stop "
                  "the run, so it does not go on without the list")
LOCK_HELD = "Another analysis run of this repository is active"
TARGET_MOVED = "the target moved; the result stays local"
TOPIC_HELD = "Another analysis run of this repository holds an overlapping scope or the same question"
OPEN_TOPIC_PR = ("An analysis result PR with an overlapping or unknown scope is open (#{}); merge or close it before the "
                 "next run of this topic")
ACTIONS = ("analyze_preflight", "analyze_denials", "analyze_request", "analyze_intake", "analyze_lock",
           "analyze_loop_start", "analyze_vm_start", "analyze_dispatch", "analyze_vm_check", "analyze_collect", "analyze_session_end", "analyze_verify",
           "analyze_plan_start", "analyze_plan_check", "analyze_plan_result", "analyze_settle",
           "analyze_run_check", "analyze_review_start", "analyze_review_diff", "analyze_review_lenses",
           "analyze_review_findings", "analyze_review_gate", "analyze_review_end", "analyze_result_check",
           "analyze_finish", "analyze_publish", "analyze_ready", "analyze_result")


def coverage_counts(result: dict[str, Any]) -> dict[str, int] | None:
    """The {covered, total} of a coverage command's result, or None when it failed or printed something else."""
    if result["exit_code"] != 0:
        return None
    try:
        return analyze.parse_coverage(result["stdout"])
    except ValueError:
        return None


class ContextState:
    """A read-only stand-in for rcf.Gates' state: the commit, check and leak helpers of rcf.Gates read only the
    context (the policy and the automation identity)."""
    def __init__(self, context: dict[str, Any]):
        self.context = context

    def get(self) -> tuple[int, dict[str, Any]]:
        return 0, {"context": json.loads(json.dumps(self.context))}

    def put(self, revision: int, value: dict[str, Any]) -> None:
        raise ValueError("The analysis gates keep their own state")


def as_object(value: Any) -> Any:
    return bench_gates.as_object(value)


def data_folder(name: str, environ: Any, cwd: Path, role: str = "analyze data_env") -> Path:
    """The folder that the variable name holds: absolute and outside the checkout at cwd."""
    value = str(environ.get(name, "")).strip()
    if not value:
        raise ValueError(rcf.unset_machine_variable(name, role))
    path = Path(value).expanduser()
    if not path.is_absolute() or any(c in value for c in ":,\n\r\0"):
        raise ValueError(name + " must hold an absolute path without : or ,")
    if path.is_symlink() or not path.is_dir():
        raise ValueError(name + " does not name a folder")
    path = path.resolve()
    if path == cwd or cwd in path.parents or path in cwd.parents:
        raise ValueError(name + " must name a folder outside the checkout")
    return path


def is_topic(value: Any) -> bool:
    """Whether a record names a topic: {entries: [str], question: str}."""
    return (isinstance(value, dict) and isinstance(value.get("question"), str) and isinstance(value.get("entries"), list)
            and all(isinstance(e, str) for e in value["entries"]))


def same_topic(record: dict[str, Any], entries: list[str], question: str) -> bool:
    """Two analyses of one question can choose the same new item ID, whatever their scopes."""
    return record["question"] == question or analyze.scopes_overlap(record["entries"], entries)


def topic_holders(value: Any) -> dict[str, Any]:
    """The holders in the topic document {holders: {run id: {entries, question, taken_at}}}, empty when free. Another
    shape raises: it is never overwritten."""
    if value == {}:
        return {}
    holders = value.get("holders") if isinstance(value, dict) else None
    if not isinstance(holders, dict) or not all(is_topic(h) for h in holders.values()):
        raise ValueError("The topic lock document has an unknown shape")
    return holders


class AnalyzeGates:
    def __init__(self, cwd: Path | None = None, artifacts: Path | None = None, run_id: str | None = None,
                 state: Any = None, archon: list[str] | None = None, clock: Callable[[], datetime] | None = None,
                 environ: dict[str, str] | None = None, live: Callable[[str], bool] | None = None,
                 sleep: Callable[[float], None] | None = None, bench_state: Callable[[int], Any] | None = None,
                 podman: str | None = None, lock_state: Any = None, topic_state: Any = None,
                 pr_scope_state: Callable[[str], Any] | None = None):
        self.cwd = Path(rcf.git(cwd or Path.cwd(), "rev-parse", "--show-toplevel")).resolve()
        self.artifacts = (artifacts or Path(os.environ["ARTIFACTS_DIR"])).resolve()
        if self.artifacts == self.cwd or self.cwd in self.artifacts.parents:
            raise ValueError("Run artifacts must live outside the checkout")
        self.artifacts.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id or os.environ["WORKFLOW_ID"]
        if not re.fullmatch(r"[a-z0-9-]{8}[A-Za-z0-9._-]{0,92}", self.run_id):
            raise ValueError("Invalid workflow ID")
        if state is None:
            state = rcf.NativeState(self.cwd, self.run_id)
            state.key = STATE_PREFIX + self.run_id
        self.state = state
        self.archon = archon if archon is not None else getattr(state, "command", None)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.environ = os.environ if environ is None else environ
        self.live = live
        self.sleep = sleep or time.sleep
        self.bench_state = bench_state or self.native_bench_state
        self.podman = podman
        self._lock_state = lock_state
        self._topic_state = topic_state
        self.pr_scope_state = pr_scope_state or self.native_pr_scope_state

    # -- storage
    def save(self, name: str, value: Any) -> Path:
        path = self.artifacts / name
        path.parent.mkdir(parents=True, exist_ok=True)
        text = value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False) + "\n"
        path.write_text(text, encoding="utf-8")
        return path

    def read(self, name: str, default: Any = None) -> Any:
        path = self.artifacts / name
        if default is not None and not path.exists():
            return default
        return json.loads(path.read_text(encoding="utf-8"))

    def get(self) -> tuple[int, dict[str, Any]]:
        return self.state.get()

    def update(self, **fields: Any) -> dict[str, Any]:
        revision, value = self.state.get()
        value.update(fields)
        self.state.put(revision, value)
        return value

    def outbound_scan(self) -> tuple[list[str], list[str], list[str]]:
        """The deny terms, allow list and literals of the policy for the outbound allowlist's second check: none
        before the run has a context (a preflight refusal, whose texts hold counts only)."""
        if not isinstance(self.get()[1].get("context"), dict):
            return [], [], []
        gates = self.gates()
        return gates.terms(), gates.allow(), gates.literals()

    def notice(self, key: str, name: str, stage: str, status: str, **values: Any) -> None:
        """One Archon notice per key, built by the outbound allowlist from NOTICES[name] and the values, with the stage
        and status labels it admits. What it refuses is not sent: a notice never fails a gate."""
        try:
            text = leakguard.build(NOTICES[name], values, *self.outbound_scan())
            labels = {"stage": leakguard.admit(NOTICE_STAGE, stage), "status": leakguard.admit(NOTICE_STATUS, status)}
        except Exception:  # noqa: BLE001 - leakguard.Withheld, a deny list that cannot be read: see the docstring
            return
        self.send_notice(key, text, labels)

    def send_notice(self, key: str, text: str, labels: dict[str, str]) -> None:
        """Sends one built notice once per key."""
        if not self.archon:
            return
        try:
            revision, state = self.state.get()
            sent = state.get("notices") or []
            if key in sent:
                return
            argv = [*self.archon, "workflow", "notice", text]
            for name, value in labels.items():
                argv += ["--label", name + "=" + value]
            if rcf.execute(argv, self.cwd, timeout=30)["exit_code"] == 0:
                state["notices"] = (sent + [key])[-rcf.NOTICES_KEPT:]
                self.state.put(revision, state)
        except Exception:  # noqa: BLE001 - see the docstring
            pass

    def context(self) -> dict[str, Any]:
        context = self.get()[1].get("context")
        if not isinstance(context, dict):
            raise ValueError("The analysis run is not initialized")
        return context

    def policy(self) -> dict[str, Any]:
        return self.context()["analyze"]

    def loop_state(self) -> tuple[int, dict[str, Any], dict[str, Any]]:
        """The open loop's number, the run state and the loop's entry."""
        state = self.get()[1]
        number = state.get("loop_open")
        if not isinstance(number, int):
            raise ValueError("No analysis loop is open")
        return number, state, (state.get("loops") or {}).get(str(number)) or {}

    # -- the rcf.Gates helpers: checks under isolation, the leak filter, the signed commit
    def rcf_policy(self, context: dict[str, Any] | None = None) -> dict[str, Any]:
        """The parts of the project policy the rcf.Gates helpers read: device access, the deny lists, the bench
        variables (they are secrets of every command) and the leak filter's literals."""
        context = context if context is not None else self.context()
        return {k: context[k] for k in ("allow_device_access", "deny_list_env", "leak_allow", "leak_allow_literals",
                                        "bench", "target_remote", "target_branch", "check_niceness", "check_jobs")
                if context.get(k) is not None}

    def gates(self, context: dict[str, Any] | None = None, base_sha: str | None = None) -> rcf.Gates:
        """rcf.Gates' helpers on this run's context. base_sha: the commit the run's own commits start after (the
        signature check of publish)."""
        context = context if context is not None else self.context()
        extra = {"base_sha": base_sha} if base_sha else {}
        return rcf.Gates(cwd=self.cwd, artifacts=self.artifacts, order_id=self.run_id,
                         state=ContextState({"policy": self.rcf_policy(context),
                                             "identity_public": context.get("identity_public"), **extra}),
                         baselines=object())

    @staticmethod
    def target_of(context: dict[str, Any]) -> tuple[str, str]:
        """The target remote and branch of the policy (as rcf-deliver: origin and main by default)."""
        return str(context.get("target_remote") or "origin"), str(context.get("target_branch") or "main")

    def data_dir(self, policy: dict[str, Any] | None = None) -> Path:
        """The data folder: named by the policy's data_env, an absolute folder outside the checkout. Problems name the
        variable, never its value."""
        policy = policy or self.policy()
        return data_folder(policy["data_env"], self.environ, self.cwd)

    def kind(self) -> str:
        """The question kind the request gate recorded: protocol or ui-workflow. Every gate reads it here."""
        return str(self.read("request.json", {}).get("kind") or intake.QUESTION_KINDS[0])

    def ui(self) -> bool:
        return self.kind() == ui_workflow.KIND

    def roots(self) -> dict[str, Path]:
        """The admitted evidence folders: the data folder, and for a ui-workflow question the folder that the
        policy's ui_workflow.evidence_env names. Neither may hold the other."""
        policy = self.policy()
        roots = {"data": self.data_dir(policy)}
        if self.ui():
            name = policy["ui_workflow"]["evidence_env"]
            folder = data_folder(name, self.environ, self.cwd, "analyze ui_workflow evidence_env")
            if analyze.inside(folder, roots["data"]) or analyze.inside(roots["data"], folder):
                raise ValueError(name + " and " + policy["data_env"] + " must name folders that do not hold each other")
            roots["ui"] = folder
        return roots

    def manifests(self) -> dict[str, dict[str, str]]:
        """The manifest of each admitted root, path -> sha256."""
        found = {"data": analyze.manifest_index(self.read("manifest.json"))}
        if self.ui():
            found["ui"] = analyze.manifest_index(self.read("ui-manifest.json"))
        return found

    def run_command(self, item: dict[str, Any], label: str, folder: str,
                    context: dict[str, Any] | None = None) -> dict[str, Any]:
        """One check or the coverage check on the checkout, under the gate's isolation (no device access unless the
        policy allows it, none of the factory's secrets), with the data folder variable set. What it leaves in the
        checkout is undone. The log goes into the run's artifacts."""
        context = context if context is not None else self.context()
        policy = context["analyze"]
        gates = self.gates(context)
        before = set(rcf.changed(self.cwd))
        rcf.safe_argv(item["argv"])
        limits = rcf.check_limits(context)
        result = rcf.execute(item["argv"], self.cwd, item.get("timeout_seconds", 300),
                             env={**limits["env"], policy["data_env"]: str(self.data_dir(policy))},
                             isolate=not context.get("allow_device_access", False),
                             secrets=rcf.secrets_for(self.rcf_policy(context)), nice=limits["nice"])
        gates.remove_check_output(before)
        log = self.artifacts / folder / (label + ".log")
        log.parent.mkdir(parents=True, exist_ok=True)
        rcf.write_command_log(log, result["argv"], result["stdout"], result["stderr"])
        return {"id": label, "exit_code": result["exit_code"], "timed_out": result["timed_out"], "stdout": result["stdout"],
                "stderr": result["stderr"], "log": str(log)}

    def run_checks(self, folder: str) -> list[dict[str, Any]]:
        return [{k: v for k, v in self.run_command(c, c["id"], folder).items() if k not in ("stdout", "stderr")}
                for c in self.policy()["checks"]]

    def coverage(self, folder: str, context: dict[str, Any] | None = None) -> dict[str, int] | None:
        """The coverage check's {covered, total}, or None when it failed or printed something else."""
        context = context if context is not None else self.context()
        return coverage_counts(self.run_command(context["analyze"]["coverage"], "coverage", folder, context))

    # -- the bench session of one loop: rcf-bench's gates with this run's settings
    def native_bench_state(self, number: int) -> Any:
        state = rcf.NativeState(self.cwd, self.run_id)
        state.key = STATE_PREFIX + self.run_id + "/bench/" + str(number)
        return state

    def bench(self, number: int, create: bool = True) -> bench_gates.BenchGates:
        """rcf-bench's gates for the session planned in loop number: their own state document and artifacts folder,
        the approve node of the loop group, job number = loop number, and embedded (this run owns the agents'
        denials and its end)."""
        state = self.bench_state(number)
        gates = bench_gates.BenchGates(cwd=self.cwd, artifacts=self.artifacts / "loops" / str(number) / "bench",
                                       run_id=self.run_id, state=state, archon=self.archon, clock=self.clock,
                                       environ=self.environ, live=self.live, approve_node=APPROVE_NODE,
                                       job_number=number, embedded=True,
                                       data=lambda: (self.data_dir(), self.read("manifest.json")),
                                       run_artifacts=self.artifacts)
        if create:
            revision, value = state.get()
            if not value.get("context"):
                policy = self.context().get("bench")
                if not isinstance(policy, dict):
                    raise ValueError("The policy's analyze key does not use the bench")
                value.update(context={"schema_version": 1, "run_id": self.run_id, "bench": policy,
                                      "policy_digest": rcf.sha(policy), "commit": gates.run_commit(),
                                      "target_remote": self.target_of(self.context())[0], "created_at": rcf.now()}, stage="PLAN")
                state.put(revision, value)
        return gates

    def session_bench(self) -> tuple[int, bench_gates.BenchGates]:
        """The open loop's session: the batch that the previous loop planned and the owner answered."""
        number, _, entry = self.loop_state()
        if not (entry.get("start") or {}).get("session"):
            raise ValueError("This loop has no bench session")
        return number - 1, self.bench(number - 1)

    # -- preflight
    def analyze_preflight(self, data: dict[str, Any]) -> dict[str, Any]:
        """Before any agent starts: Archon, the analyze policy (and the bench policy when it is used), the data
        folder, the rea-container image, podman, the automation identity, a clean checkout, the agents' settings,
        and the coverage before. Records the context in the run state. Not ready: the run goes to its end."""
        problems: list[str] = []
        version = rcf.execute([*self.archon, "--version"], self.cwd) if self.archon else None
        if version is not None and (version["exit_code"] != 0 or not rcf.archon_supported(version["stdout"])):
            problems.append("Archon 0.19.x is required")
        whole: dict[str, Any] = {}
        policy: dict[str, Any] = {}
        source: dict[str, Any] = {}
        try:
            loaded, source = rcf.load_policy(rcf.checkout_reader(self.cwd))
            analyze.validate_analyze(loaded, rcf.matches, rcf.validate_commands, rcf.safe_argv, rcf.plain_relative)
            rcf.check_limits(loaded)
            rcf.validate_types({k: loaded[k] for k in ("ci_checks", "ci_wait_seconds") if k in loaded})
            whole, policy = loaded, loaded["analyze"]
        except (OSError, ValueError) as exc:
            problems.append("Analyze policy: " + str(exc))
        if whole:
            self.save("policy.json", whole)
        context: dict[str, Any] = {}
        coverage = None
        if policy:
            seconds = analyze.command_seconds(policy)
            limit = min(NODE_TIMEOUT_SECONDS[n] for n in ("verify", "result-check")) - rcf.GATE_MARGIN_SECONDS
            if seconds > limit:
                problems.append("Analyze checks and coverage can take " + str(seconds) + " s together; verify and "
                                "result-check allow " + str(limit) + " s. Lower timeout_seconds")
            context = {"schema_version": 1, "run_id": self.run_id, "analyze": policy,
                       "bench": whole.get("bench") if analyze.bench_on(policy) else None,
                       "allow_device_access": whole.get("allow_device_access", False),
                       **{k: whole[k] for k in ("check_niceness", "check_jobs") if k in whole},
                       "deny_list_env": whole.get("deny_list_env") or [],
                       "leak_allow_literals": whole.get("leak_allow_literals") or [],
                       "leak_allow": [x for x in whole.get("leak_allow") or [] if isinstance(x, str)],
                       "target_remote": whole.get("target_remote", "origin"),
                       "target_branch": whole.get("target_branch", "main"),
                       "ci_checks": whole.get("ci_checks", True),
                       "ci_wait_seconds": whole.get("ci_wait_seconds", rcf.CI_WAIT_DEFAULT),
                       "policy_digest": rcf.sha({"analyze": policy, "bench": whole.get("bench")})}
            try:
                self.data_dir(policy)
            except ValueError as exc:
                problems.append(str(exc))
            problems += self.podman_problems(policy)
            if analyze.bench_on(policy):
                problems += self.bench_problems(whole["bench"])
            try:
                gates = self.gates(context)
                context["identity_public"] = gates.identity()
                gates.prove_signing()
            except (OSError, ValueError, KeyError, TypeError) as exc:
                problems.append("Automation identity: " + str(exc))
            try:
                leakguard.deny_terms(rcf.deny_envs(self.rcf_policy(context)))
            except ValueError as exc:
                problems.append(str(exc))
        if rcf.changed(self.cwd):
            problems.append("The checkout has changes; the result commit needs a clean checkout")
        problems += rcf.agent_settings_problems(self.cwd) + self.mcp_problems() + self.unprojected_agents()
        if policy and not problems and analyze.publication(policy) == "pull-request":
            try:
                rcf.take_run_branch(self.cwd, self.run_id, RUN_BRANCH_PREFIX)
            except ValueError as exc:
                problems.append(str(exc))
        # With lock "topic" both wait for the survey's scope (analyze_lock).
        repository_lock = (bool(policy) and analyze.publication(policy) == "pull-request"
                           and analyze.lock_mode(policy) == "repository")
        if repository_lock and not problems:
            problems += self.open_result_pr_problems(self.target_of(context)[0])
        if not problems:
            coverage = self.coverage("preflight", context)
            if coverage is None:
                problems.append("The coverage check failed or did not print {covered, total}; its log is in the "
                                "run's artifacts (preflight/coverage.log)")
        if repository_lock and not problems:
            problems += self.take_repository()
        ready = not problems
        self.save("preflight.json", {"schema_version": 1, "ready": ready, "problems": problems, "coverage": coverage,
                                     "policy_source": source, "archon": version["stdout"].strip()[:80] if version else None, "checked_at": rcf.now()})
        if not ready:
            self.notice("preflight", "preflight", "preflight", "refused", problems=len(problems))
            return {"ready": False, "problems": problems[:PROBLEMS_MAX], "bench": False, "max_loops": 0,
                    "max_hypotheses": 0, "covered": 0, "total": 0}
        revision, state = self.get()
        if not state.get("context"):
            context.update(coverage_before=coverage, created_at=rcf.now())
            state.update(context=context, stage="INTAKE", loop=0)
            if repository_lock:
                state["lock"] = {"key": LOCK_KEY}  # publish releases it while this run holds it, after the PR exists
            self.state.put(revision, state)
        elif state["context"].get("policy_digest") != context["policy_digest"]:
            raise ValueError("The analyze policy changed since this run started; start a new run")
        coverage = self.context()["coverage_before"]
        return {"ready": True, "problems": [], "bench": analyze.bench_on(policy), "max_loops": analyze.setting(policy, "max_loops"),
                "max_hypotheses": analyze.setting(policy, "max_hypotheses"), "covered": coverage["covered"],
                "total": coverage["total"]}

    # -- one analysis at a time per repository, or per topic (publication pull-request)
    def open_result_pr_problems(self, remote: str, topic: tuple[list[str], str] | None = None) -> list[str]:
        """An open PR whose head is a result branch of rcf-analyze stops the run: its result would conflict with the
        next one. topic (scope entries, question key) narrows this to the PRs of an overlapping scope or the same
        question, by the record publish wrote for the PR's branch; a PR without a readable record stops the run, and
        this run's own branch does not. When gh cannot list the open PRs, the run stops too (fail closed)."""
        try:
            repo = rcf.gh_repo(self.cwd, remote)
        except ValueError as exc:
            return [PR_LIST_FAILED + " (" + str(exc)[:200] + ")"]
        listed = rcf.forge_execute(["gh", "pr", "list", "--state", "open", "--limit", PR_LIST_LIMIT, "--json",
                                    "number,headRefName", *repo], self.cwd, timeout=120)
        try:
            prs = json.loads(listed["stdout"]) if listed["exit_code"] == 0 else None
        except ValueError:
            prs = None
        if not isinstance(prs, list):
            return [PR_LIST_FAILED]
        results = sorted((p["number"], str(p.get("headRefName") or "")) for p in prs
                         if isinstance(p, dict) and isinstance(p.get("number"), int)
                         and str(p.get("headRefName") or "").startswith(RUN_BRANCH_PREFIX))
        if topic is None:
            return [OPEN_PR.format(results[0][0])] if results else []
        own = rcf.git(self.cwd, "rev-parse", "--abbrev-ref", "HEAD")
        for number, branch in results:
            if branch != own:
                record = self.pr_scope(branch)
                if record is None or same_topic(record, *topic):
                    return [OPEN_TOPIC_PR.format(number)]
        return []

    def native_pr_scope_state(self, name: str) -> Any:
        store = rcf.NativeState(self.cwd, "analyze-pr-scope")
        store.key = PR_SCOPE_PREFIX + name
        return store

    def pr_scope(self, branch: str) -> dict[str, Any] | None:
        """What publish recorded for the result PR of a branch, or None when there is no readable record."""
        name = branch.removeprefix(RUN_BRANCH_PREFIX)
        if not PR_SCOPE_NAME.fullmatch(name):
            return None
        try:
            value = self.pr_scope_state(name).get()[1]
        except (OSError, ValueError, TypeError):
            return None
        if not is_topic(value) or value.get("schema_version") != 1 or value.get("branch") != branch:
            return None
        return value

    def write_pr_scope(self, branch: str, entries: list[str], question: str) -> str:
        """Record what the result PR of a branch covers, before the PR exists. A failed write does not stop publish: a
        PR without a record stops every later topic run."""
        try:
            store = self.pr_scope_state(branch.removeprefix(RUN_BRANCH_PREFIX))
            store.put(store.get()[0], {"schema_version": 1, "branch": branch, "run_id": self.run_id,
                                       "entries": entries, "question": question})
            return "written"
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
            return "failed: " + str(exc)[:200]

    def lock_state(self) -> Any:
        """The repository's analysis lock: one native state document {run_id, taken_at}, empty when free."""
        if self._lock_state is None:
            store = rcf.NativeState(self.cwd, "analyze-lock")
            store.key = LOCK_KEY
            self._lock_state = store
        return self._lock_state

    def is_live(self, run_id: str) -> bool:
        check = self.live or bench_gates.is_live
        try:
            return bool(check(run_id))
        except Exception:  # noqa: BLE001 - fail closed: an unknown answer keeps the lock
            return True

    def take_lock(self) -> list[str]:
        """Take the repository's lock with this run's ID by compare-and-set. A holder that is live keeps it; a holder
        that has ended is taken over. A resume finds its own ID. Any doubt is a problem: preflight does not start the
        run, and publish pushes nothing."""
        try:
            store = self.lock_state()
            revision, value = store.get()
            holder = value.get("run_id") if isinstance(value, dict) else None
            if holder == self.run_id:
                return []
            if holder and self.is_live(str(holder)):
                return [LOCK_HELD]
            store.put(revision, {"run_id": self.run_id, "taken_at": rcf.now(), **({"took_over": holder} if holder else {})})
        except (OSError, ValueError, TypeError) as exc:
            return [LOCK_HELD + " or its lock could not be taken: " + str(exc)[:200]]
        return []

    def holds_lock(self) -> bool:
        """Whether this run holds the repository's lock. A doubt is no."""
        try:
            value = self.lock_state().get()[1]
        except (OSError, ValueError, TypeError):
            return False
        return isinstance(value, dict) and value.get("run_id") == self.run_id

    def release_lock(self) -> str:
        """Release the repository's lock only while this run holds it. A doubt keeps the lock (a later run takes over
        a lock whose holder has ended)."""
        try:
            store = self.lock_state()
            revision, value = store.get()
            if not isinstance(value, dict) or value.get("run_id") != self.run_id:
                return "not held"
            store.put(revision, {})
            return "released"
        except (OSError, ValueError, TypeError) as exc:
            return "kept: " + str(exc)[:200]

    # The repository's lock and the topic holders exclude each other. Every take writes its own document before it
    # reads the other one, so of two racing runs at least one sees the other. A topic take also removes an ended
    # repository holder, so a resume of that run finds it holds nothing and takes and checks again.
    def take_repository(self) -> list[str]:
        """take_lock, and no live topic holder."""
        problems = self.take_lock()
        if problems:
            return problems
        try:
            holders = topic_holders(self.topic_lock_state().get()[1])
        except (OSError, ValueError, TypeError) as exc:
            problems = [LOCK_HELD + " or the topic locks could not be read: " + str(exc)[:200]]
        else:
            if any(run != self.run_id and self.is_live(run) for run in holders):
                problems = [LOCK_HELD]
        if problems:
            self.release_lock()
        return problems

    def topic_lock_state(self) -> Any:
        if self._topic_state is None:
            store = rcf.NativeState(self.cwd, "analyze-topic-lock")
            store.key = TOPIC_LOCK_KEY
            self._topic_state = store
        return self._topic_state

    def change_topic_holders(self, change: Callable[[dict[str, Any]], dict[str, Any] | None]) -> None:
        """One compare-and-set of the topic holders: change gets them and returns the new ones, or None to write
        nothing. A lost write is tried again on a fresh read."""
        for left in reversed(range(LOCK_TRIES)):
            store = self.topic_lock_state()
            revision, value = store.get()
            holders = change(topic_holders(value))
            if holders is None:
                return
            try:
                store.put(revision, {"holders": holders} if holders else {})
                return
            except ValueError:
                if not left:
                    raise

    def take_topic(self, entries: list[str], question: str) -> list[str]:
        """Add this run to the topic holders unless a live one has an overlapping scope or the same question, all
        entries at once; ended holders go. Then no live run may hold the repository's lock. It never waits."""
        busy = False

        def add(holders: dict[str, Any]) -> dict[str, Any] | None:
            nonlocal busy
            kept = {run: h for run, h in holders.items() if run != self.run_id and self.is_live(run)}
            busy = any(same_topic(h, entries, question) for h in kept.values())
            if busy:
                return None
            return {**kept, self.run_id: {"entries": entries, "question": question, "taken_at": rcf.now()}}
        try:
            self.change_topic_holders(add)
        except (OSError, ValueError, TypeError) as exc:
            return [TOPIC_HELD + " or its lock could not be taken: " + str(exc)[:200]]
        if busy:
            return [TOPIC_HELD]
        try:
            store = self.lock_state()
            revision, value = store.get()
            holder = value.get("run_id")
            if holder and holder != self.run_id:
                if self.is_live(str(holder)):
                    self.release_topic()
                    return [LOCK_HELD]
                store.put(revision, {})
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            self.release_topic()
            return [LOCK_HELD + " or its lock could not be read: " + str(exc)[:200]]
        return []

    def release_topic(self) -> str:
        """Remove this run, and only this run, from the topic holders. A doubt keeps it."""
        held = False

        def remove(holders: dict[str, Any]) -> dict[str, Any] | None:
            nonlocal held
            held = self.run_id in holders
            return {run: h for run, h in holders.items() if run != self.run_id} if held else None
        try:
            self.change_topic_holders(remove)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
            return "kept: " + str(exc)[:200]
        return "released" if held else "not held"

    def take_and_check(self, step: dict[str, Any]) -> list[str]:
        """Take what the run's lock step names (its topic, or without scope entries the repository's lock), then check
        the open result PRs: one that another run opened before the take is seen."""
        topic = (step["entries"], step["question"]) if step.get("entries") else None
        return ((self.take_topic(*topic) if topic else self.take_repository())
                or self.open_result_pr_problems(self.target_of(self.context())[0], topic))

    def podman_problems(self, policy: dict[str, Any]) -> list[str]:
        podman = self.podman or shutil.which("podman")
        if not podman:
            return ["podman is not installed; the static lane runs rea-container with podman"]
        try:
            image = analyze.rea_image(policy)
        except ValueError as exc:
            return [str(exc)]
        found = rcf.execute([podman, "image", "exists", image], self.cwd, PODMAN_SECONDS)
        if found["exit_code"] != 0:
            return ["The rea-container image (analyze rea_image) is not on this machine. Pull it by its digest first; "
                    "the run never pulls"]
        return []

    def bench_problems(self, policy: dict[str, Any]) -> list[str]:
        """rcf-bench's preflight checks of the bench policy: the wait loop's bound, the bench host and a set job signing
        key."""
        problems = []
        rounds = -(-bench.setting(policy, "wait_seconds") // bench.setting(policy, "poll_seconds")) + 2
        if rounds > VM_WAIT_ITERATIONS:
            problems.append("Bench wait_seconds / poll_seconds needs " + str(rounds) + " status checks; the vm-wait "
                            "loop allows " + str(VM_WAIT_ITERATIONS) + ". Raise poll_seconds")
        probe = bench_gates.BenchGates(cwd=self.cwd, artifacts=self.artifacts / "bench-preflight", run_id=self.run_id,
                                       state=ContextState({}), archon=self.archon, clock=self.clock,
                                       environ=self.environ, live=self.live)
        return problems + probe.remote_problems(policy) + probe.job_key_problems(False)

    def mcp_problems(self) -> list[str]:
        folder = self.cwd / MCP_DIR
        if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
            return [MCP_DIR + " in the checkout is a symbolic link or a file; the gate writes the static lane's MCP "
                    "configuration there"]
        if rcf.git(self.cwd, "ls-files", "--", MCP_DIR):
            return ["The project tracks files in " + MCP_DIR + "; the gate writes the static lane's MCP configuration there"]
        return []

    def unprojected_agents(self) -> list[str]:
        path = rcf.pack_root() / "rcf-analyze" / "rcf-analyze.yaml"
        try:
            missing = rcf.unprojected_agent_nodes(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return ["Cannot check which Claude settings the agents load: " + str(exc)]
        return ["Agent nodes " + ", ".join(missing) + " do not set settingSources: [project]; run the pack as released"] if missing else []

    # -- denials and the MCP server of the static lane
    def volume(self) -> str:
        return "rcf-rea-" + self.run_id

    def rea_config(self) -> dict[str, Any]:
        """The MCP configuration of the static lane: rea-container under podman for this run only. No network, no
        capabilities, a read-only root, the data folder read-only and one output volume of this run."""
        policy = self.policy()
        podman = self.podman or shutil.which("podman")
        if not podman:
            raise ValueError("podman is not installed")
        args = ["run", "-i", "--rm", "--pull=never", "--network=none", "--cap-drop=ALL",
                "--security-opt=no-new-privileges", "--read-only", "--tmpfs", "/tmp:rw,size=1g",
                "--tmpfs", "/home/node:rw,size=512m,mode=1777", "-v", str(self.data_dir(policy)) + ":/samples:ro",
                "-v", self.volume() + ":/out:U", analyze.rea_image(policy)]
        return {"mcpServers": {REA_SERVER: {"command": str(Path(podman).resolve()), "args": args, "env": {}}}}

    def write_rea_config(self) -> None:
        problems = self.mcp_problems()
        if problems:
            raise ValueError("; ".join(problems))
        folder = self.cwd / MCP_DIR
        folder.mkdir(exist_ok=True)
        for name, text in ((MCP_IGNORE, MCP_IGNORE_TEXT), (MCP_FILE, json.dumps(self.rea_config(), indent=2) + "\n")):
            temporary = self.cwd / (name + ".rcf-tmp")
            temporary.write_text(text, encoding="utf-8")
            os.replace(temporary, self.cwd / name)
        seen = [n for n in rcf.changed(self.cwd) if n.startswith(MCP_DIR + "/")]
        if seen:
            self.remove_rea_config()
            raise ValueError("git does not ignore the static lane's MCP configuration in this checkout")

    def remove_rea_config(self) -> list[str]:
        folder = self.cwd / MCP_DIR
        ignore = self.cwd / MCP_IGNORE
        try:
            ours = (not folder.is_symlink() and ignore.is_file() and not ignore.is_symlink()
                    and ignore.read_text(encoding="utf-8") == MCP_IGNORE_TEXT)
        except (OSError, UnicodeError):
            ours = False
        if not ours:
            return []
        shutil.rmtree(folder)
        return [MCP_DIR]

    def analyze_denials(self, data: dict[str, Any]) -> dict[str, Any]:
        """The agents' read denials (as in rcf-bench) and the static lane's MCP configuration; again on every resume
        (always_run), because finish removes both."""
        bench_gates.write_denials(self.cwd)
        self.write_rea_config()
        return {"written": True}

    # -- request
    def analyze_request(self, data: dict[str, Any]) -> dict[str, Any]:
        """The question of the run for the agents: the run's message, or the title and body of the issue the intake gate
        checked (.shared/intake.py). The agents read this output, never the issue tracker."""
        found = intake.request(data, "analyze", self.cwd)
        kind = intake.question_kind(found["request"])
        if kind == ui_workflow.KIND and "ui_workflow" not in self.policy():
            raise intake.refuse("ui_workflow_not_admitted")
        # The question goes into a result PR's body (publish); the text stays in the artifacts, the state keeps the number.
        self.save("request.json", {"schema_version": 1, "request": found["request"], "issue": found["issue"],
                                   "source": found["source"], "kind": kind})
        found["kind"] = kind
        if self.get()[1].get("context"):
            self.update(request={"issue": found["issue"], "source": found["source"]})
        return found

    # -- intake
    def analyze_intake(self, data: dict[str, Any]) -> dict[str, Any]:
        """Hash every file of the data folder into manifest.json in the run's artifacts, and for a ui-workflow question
        every file of the UI evidence folder into ui-manifest.json. On a resume the folders must still match."""
        roots = self.roots()
        manifest = analyze.build_manifest(roots["data"])
        ui = analyze.build_manifest(roots["ui"]) if "ui" in roots else None
        state = self.get()[1]
        if state.get("intake"):
            if manifest["digest"] != state["intake"]["digest"] or (ui and ui["digest"] != state["intake"].get("ui_digest")):
                raise ValueError("The data folder changed since this run started; start a new run")
        else:
            self.save("manifest.json", manifest)
            self.save("loops/0/manifest.json", manifest)
            if ui:
                self.save("ui-manifest.json", ui)
            self.update(intake={"files": manifest["count"], "bytes": manifest["bytes"], "digest": manifest["digest"],
                                **({"ui_digest": ui["digest"]} if ui else {})}, stage="SURVEY")
            self.notice("intake", "intake", "intake", "hashed", files=manifest["count"] + (ui["count"] if ui else 0))
        return {"files": manifest["count"], "bytes": manifest["bytes"], "manifest": str(self.artifacts / "manifest.json"),
                "data_dir": str(roots["data"]), "ui_dir": str(roots.get("ui", "")),
                "ui_manifest": str(self.artifacts / "ui-manifest.json") if ui else ""}

    def check_data(self) -> dict[str, Any]:
        """The data folder (and the UI evidence folder) must match the manifests of this run (intake, plus the outputs
        of its sessions)."""
        manifest = self.read("manifest.json")
        roots = self.roots()
        if (analyze.build_manifest(roots["data"])["digest"] != manifest["digest"]
                or ("ui" in roots and analyze.build_manifest(roots["ui"])["digest"] != self.read("ui-manifest.json")["digest"])):
            raise ValueError("The data folder changed outside this run; start a new run")
        return manifest

    # -- the lock of the survey's scope (analyze.lock "topic")
    def analyze_lock(self, data: dict[str, Any]) -> dict[str, Any]:
        """After the survey. With publication pull-request and lock "topic": take the lock of the survey's scope and
        question, or the repository's lock when the scope is every file or too long to record, then check the open
        result PRs. Busy: release what was taken, and the run goes to its end. Otherwise preflight did this, or there
        is no lock: pass."""
        policy = self.policy()
        mode = "repository" if analyze.publication(policy) == "pull-request" else "none"
        entries: list[str] = []
        problems: list[str] = []
        if mode == "repository" and analyze.lock_mode(policy) == "topic":
            scope = self.survey_scope(data.get("survey"))
            # Every ui-workflow run writes one file and one ID sequence: it takes the repository's lock.
            if not self.ui() and not scope["all"] and len(json.dumps(scope["entries"])) <= TOPIC_RECORD_MAX:
                mode, entries = "topic", scope["entries"]
            step = {"entries": entries, "question": self.question_key(), "ready": None, "problems": []}
            # Recorded before the take, so publish releases also what a failed node left.
            self.update(lock_step=step, **({} if entries else {"lock": {"key": LOCK_KEY}}))
            problems = self.take_and_check(step)
            if problems:
                self.release_topic() if entries else self.release_lock()
                self.notice("lock", "lock", "lock", "refused")
            self.update(lock_step={**step, "ready": not problems, "problems": problems})
        return {"ready": not problems, "problems": problems[:PROBLEMS_MAX], "mode": mode, "entries": len(entries)}

    # -- loops
    def analyze_loop_start(self, data: dict[str, Any]) -> dict[str, Any]:
        """The first node of each loop: the next loop number, and whether a batch of the previous loop waits for its
        session (the owner answered it at the end of that loop). vm_start comes from the checked plan, the policy and
        the answer; vm-start checks the answer against Archon's record. A resume of an open loop gets its stored
        start; once the loop's session ended, without the session, so the repeat of a loop whose lane failed does not
        touch the bench host again."""
        revision, state = self.get()
        policy = self.context()["analyze"]
        loops = state.get("loops") or {}
        if isinstance(state.get("loop_open"), int):
            entry = loops[str(state["loop_open"])]
            if not entry.get("session_end"):
                return entry["start"]
            return {**entry["start"], "session": False, "vm_start": False,
                    "reason": "Loop " + str(state["loop_open"]) + " repeats its lanes; its session ended"}
        number = state.get("loop", 0) + 1
        previous = loops.get(str(number - 1)) or {}
        session = bool(previous.get("planned")) and not state.get("ended")
        vm_start = False
        if session:
            gates = self.bench(number - 1)
            plan = gates.read("plan.json")
            decision = as_object(data.get("decision"))
            vm_start = (isinstance(decision, dict) and decision.get("decision") == "approve"
                        and bool(bench_gates.numbered(plan, "vm")) and bool(bench_gates.bench.agents(gates.policy())))
        scope = self.survey_scope(data.get("survey"))
        start = {"loop": number, "session": session, "vm_start": vm_start,
                 "max_hypotheses": analyze.setting(policy, "max_hypotheses"),
                 "reason": ("A batch of loop " + str(number - 1) + " waits for its session" if session
                            else "Loop " + str(number) + " analyses the data folder"),
                 "grading": analyze.grading_text(policy), "scope": str(self.artifacts / "scope.json"),
                 "subjects": str(self.artifacts / "subjects.json"),
                 "scope_files": scope["files"], "scope_all": scope["all"], "kind": self.kind(),
                 "inventory": self.ui_current() if self.ui() else "",
                 "ui_rules": ui_workflow.RULES_TEXT if self.ui() else ""}
        loops[str(number)] = {"start": start}
        state.update(loop=number, loop_open=number, loops=loops, stage="LOOP")
        self.state.put(revision, state)
        return start

    def survey_scope(self, survey: Any) -> dict[str, Any]:
        """The data files the question applies to (scope.json), checked against the manifest once, in the first loop;
        and the survey's subjects: the canonical names for the lanes (subjects.json), which also rank the open
        questions. Later loops read what the first one wrote; scope.json is written last."""
        if (self.artifacts / "scope.json").is_file():
            return self.read("scope.json")
        survey = as_object(survey)
        scope = analyze.scope_of(survey, analyze.manifest_index(self.read("manifest.json")))
        subjects, problems = analyze.canonical_subjects(survey)
        self.save("subjects.json", {"schema_version": 1, "subjects": subjects, "problems": problems})
        self.save("scope.json", scope)
        return scope

    def named_subjects(self) -> set[str]:
        return set(map(analyze.subject_key, self.read("subjects.json", {"subjects": []}).get("subjects") or []))

    def analyze_vm_start(self, data: dict[str, Any]) -> dict[str, Any]:
        return self.session_bench()[1].bench_vm_start(data)

    def analyze_dispatch(self, data: dict[str, Any]) -> dict[str, Any]:
        return self.session_bench()[1].bench_dispatch(data)

    def analyze_vm_check(self, data: dict[str, Any]) -> dict[str, Any]:
        """One status check of the session's VM job (rcf-bench's vm-check). A durable wait cannot sit in a loop inside
        the loops group (Archon refuses a wait nested below another loop group), so this node waits itself: after a
        check that found the job waiting, it waits until the next check is due (poll_seconds later, at the latest the
        deadline), then checks again."""
        _, gates = self.session_bench()
        policy = gates.policy()
        state = gates.get()[1]
        record, job = state.get("vm") or {}, state.get("job") or {}
        if record.get("state") in bench_gates.WAITING_STATES and record.get("at") and job.get("deadline_at"):
            due = min(bench_gates.parse_time(record["at"]) + timedelta(seconds=bench.setting(policy, "poll_seconds")),
                      bench_gates.parse_time(job["deadline_at"]))
            seconds = (due - self.clock()).total_seconds()
            if seconds > 0:
                self.sleep(min(seconds, bench.setting(policy, "poll_seconds")))
        return gates.bench_vm_check({})

    def analyze_collect(self, data: dict[str, Any]) -> dict[str, Any]:
        return self.session_bench()[1].bench_collect(data)

    def analyze_session_end(self, data: dict[str, Any]) -> dict[str, Any]:
        """After the session nodes, in every loop. With a session: rcf-bench's finish for it (the after steps if
        collect did not run them, CANCELLED when the job is not done, a copy of what exists, the job folder goes, the
        lock is released), then the verified outputs of a done session go into the data folder and the manifest. A
        rejected or failed session ends the loops. Decides whether the lanes run: not after the loops ended (a loop
        whose lanes failed twice)."""
        number, state, entry = self.loop_state()
        if entry.get("session_end"):
            return {**entry["session_end"], "analyse": entry["session_end"]["analyse"] and not state.get("ended")}
        start = entry.get("start") or {}
        session, analyse, outputs, ended = "NONE", not state.get("ended"), 0, None
        if start.get("session"):
            gates = self.bench(number - 1)
            dispatched = gates.get()[1].get("dispatch") or {}
            if not dispatched:
                raise ValueError("The session was not dispatched")
            if not dispatched.get("approved"):
                session, analyse, ended = "REJECTED", False, "The owner rejected the session of loop " + str(number - 1)
            else:
                gates.bench_finish({})
                collect = gates.get()[1].get("collect") or {}
                session = str(collect.get("status") or "INCOMPLETE")
                if session == "DONE":
                    outputs = self.take_outputs(gates)
                else:
                    analyse, ended = False, "The session of loop " + str(number - 1) + " ended " + session.lower()
        manifest = self.check_data()
        result = {"loop": number, "session": session, "analyse": analyse, "outputs": outputs,
                  "files": manifest["count"], "manifest": str(self.artifacts / "manifest.json"),
                  "data_dir": str(self.data_dir())}
        revision, state = self.get()
        state["loops"][str(number)]["session_end"] = result
        if ended:
            state["ended"] = ended
        self.state.put(revision, state)
        self.save("loops/" + str(number) + "/session-end.json", result)
        if session != "NONE":
            self.notice("session-" + str(number), "session", "session", session.lower(), loop=number,
                        session=session.lower(), outputs=outputs)
        return result

    def take_outputs(self, gates: bench_gates.BenchGates) -> int:
        """Copy the verified outputs of a done session (job/out/) into <data folder>/bench-<job id>/, check each copy
        against its hash, and extend the manifest by exactly these files. A folder of that name already there, or any
        other change of the data folder, fails closed."""
        if not (gates.artifacts / "job.json").is_file():
            return 0  # bench-host commands only: no job, no outputs
        job = gates.read("job.json")
        source = gates.artifacts / "job" / "out"
        before = self.check_data()
        folder = self.data_dir()
        target = folder / (SESSION_FOLDER + job["job_id"])
        if target.exists() or target.is_symlink():
            raise ValueError("The data folder already holds the outputs of job " + job["job_id"])
        names = sorted(p.name for p in source.iterdir()) if source.is_dir() else []
        target.mkdir()
        added = []
        for name in names:
            path = source / name
            if path.is_symlink() or not path.is_file() or not bench.valid_output_name(name):
                raise ValueError("A session output is not a regular file with a valid name")
            shutil.copyfile(path, target / name)
            digest = analyze.file_sha256(target / name)
            if digest != analyze.file_sha256(path):
                raise ValueError("A session output changed while it was copied into the data folder")
            added.append({"path": (target / name).relative_to(folder).as_posix(), "sha256": digest,
                          "bytes": (target / name).stat().st_size})
        after = analyze.build_manifest(folder)
        expected = sorted(before["files"] + added, key=lambda f: f["path"])
        if after["files"] != expected:
            raise ValueError("The data folder changed outside this run while the session outputs were taken in")
        self.save("manifest.json", after)
        self.save("loops/" + str(self.loop_state()[0]) + "/manifest.json", after)
        self.update(intake={"files": after["count"], "bytes": after["bytes"], "digest": after["digest"]})
        return len(added)

    def analyze_verify(self, data: dict[str, Any]) -> dict[str, Any]:
        """The gate of each loop. Checks both lanes' hypotheses against the format and the manifest (a hypothesis with
        a problem is refused as a whole; the static lane's C and E need a location), leaves out the text of an
        observation and the whole search note that the leak filter finds something in, downgrades those that miss the
        policy's grading rules, merges them with the earlier loops', runs the policy's checks on the real files and
        the coverage check. A hypothesis of a grade in commit_grades without a conflict is a candidate; it is
        confirmed only when result-check passes with the result's change in place. Everything else is open; at most
        max_open_questions of it become open questions. With the bench, bench work (analyze.BENCH_KINDS) is selected
        first, and a session is planned only when the selection holds some."""
        number, state, entry = self.loop_state()
        if entry.get("verified"):
            return entry["verified"]
        if self.ui():
            return self.ui_verify(number, data)
        policy = self.policy()
        manifest = self.check_data()
        files = analyze.manifest_index(manifest)
        limit = analyze.setting(policy, "max_hypotheses")
        found: list[dict[str, Any]] = []
        problems: list[str] = []
        downgrades: list[dict[str, Any]] = []
        notes: list[dict[str, Any]] = []
        dropped: list[dict[str, Any]] = []
        gates = self.gates()
        terms, literals = gates.terms(), gates.literals()

        def scan(text: str) -> list[str]:
            return leakguard.scan_text(text, terms, LANE_TEXT_CODES, literals=literals)

        for lane in PROTOCOL_LANES:
            output = as_object(data.get(lane))
            valid, refused, lowered, withheld = analyze.lane_results(output, files, limit,
                                                                     need_location=lane == "static",
                                                                     grading=policy.get("grading"),
                                                                     matches=rcf.matches, scan=scan)
            noted, left_out = analyze.lane_notes(output, scan)
            found += [{**h, "lane": lane, "loop": number} for h in valid]
            problems += [lane + " " + p for p in refused]
            downgrades += [{"lane": lane, **d} for d in lowered]
            notes += [{"lane": lane, "loop": number, **note} for note in noted]
            dropped += [{"lane": lane, **d} for d in withheld + left_out]
        merged = analyze.merge(self.read("hypotheses.json", []) + found, analyze.commit_grades(policy))
        folder = "loops/" + str(number)
        checks = self.run_checks(folder + "/checks")
        coverage = self.coverage(folder + "/checks")
        failing = [c["id"] for c in checks if c["exit_code"] != 0]
        candidates = [h for h in merged if h["status"] == "candidate"]
        bench_kinds = analyze.BENCH_KINDS if analyze.bench_on(policy) else ()
        questions = analyze.open_questions(merged, analyze.setting(policy, "max_open_questions"), self.named_subjects(),
                                           bench_kinds)
        plan = any(q["kind"] in bench_kinds for q in questions) and number < analyze.setting(policy, "max_loops")
        self.save(folder + "/hypotheses.json", {"valid": found, "problems": problems, "downgrades": downgrades,
                                                "notes": notes, "dropped": dropped})
        self.save(folder + "/checks.json", {"checks": checks, "coverage": coverage})
        self.save(folder + "/open-questions.json", {"schema_version": 1, "loop": number, "questions": questions})
        self.save("hypotheses.json", merged)
        result = {"loop": number, "valid": len(found), "refused": len(problems), "downgraded": len(downgrades),
                  "candidates": len(candidates), "open": len(questions), "checks_pass": not failing, "failing": failing,
                  "covered": coverage["covered"] if coverage else -1, "total": coverage["total"] if coverage else -1,
                  "plan": plan, "questions": str(self.artifacts / folder / "open-questions.json")}
        revision, state = self.get()
        state["loops"][str(number)]["verified"] = result
        self.state.put(revision, state)
        checks = "pass" if not failing else "fail"
        self.notice("verify-" + str(number), "verify", "verify", checks, loop=number, candidates=len(candidates),
                    open=len(questions), refused=len(problems), downgraded=len(downgrades), checks=checks)
        return result

    # -- a ui-workflow question (docs/analyze.md, UI-workflow questions)
    def ui_head(self) -> dict[str, Any]:
        """The result file at HEAD, which must pass its own gate; no file is an empty document."""
        path = self.policy()["ui_workflow"]["result_path"]
        try:
            head = ui_workflow.parse(self.gates().earlier_content(path, None)[0])
        except ValueError:
            head = None
        if head is None or ui_workflow.validate(head, ui_workflow.empty(), None):
            raise ValueError("The UI-workflow result at HEAD does not pass its gate; repair it before the next run")
        return head

    def ui_inventory(self) -> dict[str, Any]:
        return self.read("ui/inventory.json", ui_workflow.new_inventory())

    def ui_current(self) -> str:
        """ui/current.json for the ui lane: the result file at HEAD with this run's entries in place."""
        return str(self.save("ui/current.json", ui_workflow.merged(self.ui_head(), self.ui_inventory())))

    def ui_verify(self, number: int, data: dict[str, Any]) -> dict[str, Any]:
        """verify of a ui-workflow loop: the ui lane's proposals through ui_workflow.merge_proposals against the
        admitted roots' manifests, the leak filter on the neutral fields and raw data anywhere. The accepted ones get
        their IDs in the run's inventory; the gaps become the loop's open questions, bench work first."""
        policy = self.policy()
        self.check_data()
        gates = self.gates()
        terms, literals = gates.terms(), gates.literals()
        output = as_object(data.get("ui"))
        inventory, problems, accepted = ui_workflow.merge_proposals(
            self.ui_inventory(), self.ui_head(), output.get("observations") if isinstance(output, dict) else None,
            self.manifests(), lambda text: leakguard.scan_text(text, terms, LANE_TEXT_CODES, literals=literals),
            lambda text: leakguard.scan_text(text, [], DATA_CODES), analyze.setting(policy, "max_hypotheses"))
        folder = "loops/" + str(number)
        bench_kinds = analyze.BENCH_KINDS if analyze.bench_on(policy) else ()
        questions = ui_workflow.open_questions(list(inventory["observations"].values()),
                                               analyze.setting(policy, "max_open_questions"), bench_kinds)
        plan = any(q["kind"] in bench_kinds for q in questions) and number < analyze.setting(policy, "max_loops")
        self.save(folder + "/ui.json", {"accepted": accepted, "problems": problems})
        self.save(folder + "/open-questions.json", {"schema_version": 1, "loop": number, "questions": questions})
        self.save("ui/inventory.json", inventory)
        changed = len(inventory["observations"])
        result = {"loop": number, "valid": accepted, "refused": len(problems), "downgraded": 0, "candidates": changed,
                  "open": len(questions), "checks_pass": True, "failing": [], "covered": -1, "total": -1,
                  "plan": plan, "questions": str(self.artifacts / folder / "open-questions.json")}
        revision, state = self.get()
        state["loops"][str(number)]["verified"] = result
        self.state.put(revision, state)
        self.notice("verify-" + str(number), "ui-verify", "verify", "pass", loop=number, observations=changed,
                    open=len(questions), refused=len(problems))
        return result

    def ui_closing_line(self, number: int) -> str:
        """The sentence the owner's batch approval adds for a ui-workflow loop: the IDs of the observations the batch
        is meant to close. IDs only, never the gap's text."""
        questions = self.read("loops/" + str(number) + "/open-questions.json")["questions"]
        ids = [q["subject"] for q in questions if q["kind"] in analyze.BENCH_KINDS]
        return "This batch is meant to close: " + ", ".join(ids) + "." if ids else ""

    # -- the experiment plan: rcf-bench's plan gate, per loop
    def analyze_plan_start(self, data: dict[str, Any]) -> dict[str, Any]:
        number, _, _ = self.loop_state()
        gates = self.bench(number)
        started = gates.bench_plan_start({})
        policy = gates.policy()
        commands = [{"id": c["id"], "params": c.get("params", {}), "argv": c["argv"]} for c in policy["commands"]]
        return {**started, "commands": json.dumps(commands, ensure_ascii=False),
                "max_steps": bench.setting(policy, "max_steps"), "bench_kinds": ", ".join(analyze.BENCH_KINDS),
                "questions": str(self.artifacts / "loops" / str(number) / "open-questions.json")}

    def analyze_plan_check(self, data: dict[str, Any]) -> dict[str, Any]:
        return self.bench(self.loop_state()[0]).bench_plan_check(data)

    def failed_lanes(self) -> list[str]:
        """The lanes that failed in this iteration of the loops group, from Archon's node outcomes. A failed lane fails
        the group at the end of its iteration, and a resume runs that iteration again and so replaces the lane's entry,
        so a failed lane entry is always this iteration's. Outcomes that are missing name no failed lane, so a doubt
        lets the loop count."""
        nodes = rcf.node_outcomes()
        return [lane for lane in LANES if any(n.get("node_id") == LOOP_GROUP + "." + lane and n.get("state") == "failed"
                                              for n in nodes)]

    def analyze_plan_result(self, data: dict[str, Any]) -> dict[str, Any]:
        """The last gate of each loop, also when the loop analysed nothing: PASS with the batch for the owner when a
        plan passed (the loops go on after the owner's answer), else NONE or STOPPED and the loops end. A loop whose
        lane failed stays open and does not count: Archon fails the loops group, and the resume repeats the loop under
        its number. A second failure of the same loop ends the loops; the resume then closes it without the lanes."""
        number, state, entry = self.loop_state()
        if entry.get("plan_result"):
            return entry["plan_result"]
        policy = self.policy()
        verified = entry.get("verified") or {}
        failed = [] if verified else self.failed_lanes()
        if failed:
            return self.interrupted(number, failed)
        ended = state.get("ended")
        planned = False
        if not verified:
            result = {"status": "NONE", "continue": False, "ask": "", "reason": str(ended or "The loop analysed nothing")}
        elif not verified.get("plan"):
            reason = ("Nothing is open" if not verified.get("open") else
                      "The policy does not use the bench; open-questions.json holds what stays open"
                      if not analyze.bench_on(policy) else
                      "No open question is bench work (" + " or ".join(analyze.BENCH_KINDS) + ")"
                      if not any(q["kind"] in analyze.BENCH_KINDS
                                 for q in self.read("loops/" + str(number) + "/open-questions.json")["questions"]) else
                      "The loop limit (max_loops " + str(analyze.setting(policy, "max_loops")) + ") is reached")
            ended = ended or reason
            result = {"status": "NONE", "continue": False, "ask": "", "reason": reason}
        else:
            planned_result = self.bench(number).bench_plan_result({
                "closing": self.ui_closing_line(number) if self.ui() else "",
                "on_reject": "The run analyses the outputs in its next loop. Reject to end the loops; the run goes to "
                             "its result with what is confirmed."})
            if planned_result["status"] == "PASS":
                planned = True
                result = {"status": "PASS", "continue": True, "ask": planned_result["ask"],
                          "reason": "A batch waits for the owner's approval"}
            else:
                ended = ended or "The experiment plan stopped: " + planned_result["reason"]
                result = {"status": "STOPPED", "continue": False, "ask": "", "reason": planned_result["reason"]}
        revision, state = self.get()
        state["loops"][str(number)].update(plan_result=result, planned=planned)
        state["loop_open"] = None
        if ended:
            state["ended"] = ended
        self.state.put(revision, state)
        return result

    def interrupted(self, number: int, failed: list[str]) -> dict[str, Any]:
        revision, state = self.get()
        entry = state["loops"][str(number)]
        entry["interrupted"] = attempts = int(entry.get("interrupted", 0)) + 1
        lanes = " and ".join(failed) + (" lane" if len(failed) == 1 else " lanes")
        if attempts == 1:
            reason = ("Loop " + str(number) + ": the " + lanes + " failed; resume the run to repeat the loop (it does not "
                      "count toward max_loops)")
        else:
            reason = "The lanes of loop " + str(number) + " failed twice; the loops end"
            state["ended"] = state.get("ended") or reason
        self.state.put(revision, state)
        self.notice("interrupted-" + str(number) + "-" + str(attempts),
                    "interrupted-first" if attempts == 1 else "interrupted-twice", "loop", "interrupted", loop=number,
                    **({"lanes": failed} if attempts == 1 else {}))
        return {"status": "NONE", "continue": False, "ask": "", "reason": reason}

    # -- after the loops
    def analyze_settle(self, data: dict[str, Any]) -> dict[str, Any]:
        """What the loops leave: the candidates for the result, and open-questions.json for what stays open (subject,
        property, what is unknown, an observation that could settle it and its kind): at most max_open_questions,
        ranked (analyze.open_questions); the rest stay in hypotheses.json. Its capture and bench_change entries are work
        for a session at the radio; static and review entries are desk work."""
        state = self.get()[1]
        if state.get("settled"):
            return {**state["settled"], "metrics": self.settle_metrics()}
        if self.ui():
            return self.ui_settle(state)
        policy = self.policy()
        merged = self.read("hypotheses.json", [])
        candidates = [h for h in merged if h["status"] == "candidate"]
        questions = analyze.open_questions(merged, analyze.setting(policy, "max_open_questions"), self.named_subjects())
        self.save("open-questions.json", {"schema_version": 1, "questions": questions})
        self.save("candidates.json", {"schema_version": 1, "candidates": candidates})
        if candidates and not state.get("fresh_base"):
            fresh = self.fresh_base()
            self.save("fresh-base.json", fresh)
            self.update(fresh_base=fresh)
        reason = str(state.get("ended") or "The loops ended")
        notes_file = analyze.notes_file(policy, self.question_key(), self.run_id)
        result = {"write": bool(candidates), "review": bool(candidates), "kind": self.kind(),
                  "candidates": len(candidates), "open": len(questions),
                  "hypotheses": str(self.artifacts / "candidates.json"),
                  "questions": str(self.artifacts / "open-questions.json"), "reason": reason[:300],
                  "docs_paths": json.dumps(policy["docs_paths"]), "test_paths": json.dumps(policy["test_paths"]),
                  "notes_path": notes_file, "notes_new": "notes_dir" in policy,
                  "generated_paths": json.dumps(policy.get("generated_paths") or []),
                  "new_id": policy.get("new_id", "").replace("{issue}", self.question_key())}
        self.update(settled=result, stage="RESULT" if candidates else "OPEN")
        self.notice("settle", "settle", "settle", "write" if candidates else "open", candidates=len(candidates),
                    open=len(questions))
        return {**result, "metrics": self.settle_metrics()}

    def ui_settle(self, state: dict[str, Any]) -> dict[str, Any]:
        """settle of a ui-workflow question: the gate writes the result file itself, from the run's inventory on the
        fresh base, and the owner reviews it (the review stage's owner wait, without the agent review). No change: the
        run ends with what stays open."""
        policy = self.policy()
        inventory = self.ui_inventory()
        items = list(inventory["observations"].values())
        questions = ui_workflow.open_questions(items, analyze.setting(policy, "max_open_questions"))
        self.save("open-questions.json", {"schema_version": 1, "questions": questions})
        self.save("candidates.json", {"schema_version": 1, "candidates": items})
        path = policy["ui_workflow"]["result_path"]
        if items:
            if not state.get("fresh_base"):
                fresh = self.fresh_base()
                self.save("fresh-base.json", fresh)
                self.update(fresh_base=fresh)
            target = self.cwd / path
            if not analyze.inside(target.parent.resolve(), self.cwd) or target.is_symlink():
                raise ValueError("The UI-workflow result path leaves the checkout")
            target.parent.mkdir(parents=True, exist_ok=True)
            head = self.ui_head()
            target.write_bytes(ui_workflow.render(head, inventory))
            self.save("ui/report.md", ui_workflow.report(ui_workflow.merged(head, inventory), inventory))
            self.update(review={"outcome": "ASK", "kept": [], "open": None, "ui": True,
                                "snapshot": list(self.gates().snapshot())})
        reason = str(state.get("ended") or "The loops ended")
        result = {"write": bool(items), "review": False, "kind": self.kind(), "candidates": len(items),
                  "open": len(questions), "hypotheses": str(self.artifacts / "candidates.json"),
                  "questions": str(self.artifacts / "open-questions.json"), "reason": reason[:300],
                  "docs_paths": json.dumps(policy["docs_paths"]), "test_paths": json.dumps(policy["test_paths"]),
                  "notes_path": path, "notes_new": False, "generated_paths": json.dumps(policy.get("generated_paths") or []),
                  "new_id": ""}
        self.update(settled=result, stage="RESULT" if items else "OPEN")
        self.notice("settle", "ui-settle", "settle", "write" if items else "open", observations=len(items),
                    open=len(questions))
        return {**result, "metrics": self.settle_metrics()}

    def settle_metrics(self) -> list[dict[str, Any]]:
        """The records of the settled analysis, from the files settle saved. Never kept in the run state."""
        candidates = self.read("candidates.json", {}).get("candidates", [])
        grades = [c["grade"] for c in candidates]
        return rcf.metric_records({
            "rcf.analyze_candidates": len(candidates), "rcf.analyze_candidates_confirmed": grades.count("C"),
            "rcf.analyze_candidates_evidence": grades.count("E"),
            "rcf.analyze_open": len(self.read("open-questions.json", {}).get("questions", []))})

    def analyze_run_check(self, data: dict[str, Any]) -> dict[str, Any]:
        """Run one of the policy's analyze checks for the result agent, on the checkout as it is now, as verify and
        result-check run it. Only while the result is written, and never a change with a file outside docs_paths and
        test_paths or with a leak finding. It also returns the codes of result-check's static test rules that the change
        breaks now (test_rules), from result_changes, the function result-check judges with: codes only. The result
        only informs the agent: result-check applies further rules, runs every check again and decides."""
        state = self.get()[1]
        if not (state.get("settled") or {}).get("write") or state.get("result_check"):
            raise ValueError("run_check works only while the result is written")
        context = self.context()
        checks = {c["id"]: c for c in context["analyze"]["checks"]}
        check_id = str(data.get("id") or "")
        if check_id not in checks:
            raise ValueError("Unknown check " + json.dumps(check_id[:100]) + "; the policy's analyze checks are "
                             + ", ".join(checks))
        _, _, problem_codes, leaks = self.result_changes(self.gates(context), state["settled"]["notes_path"])
        leak_codes = {r for f in leaks for r in f["reasons"]}
        test_rules = sorted((problem_codes | leak_codes) & set(TEST_RULE_CODES))
        refused = (problem_codes & {"scope"}) | leak_codes
        if refused:
            raise ValueError("run_check runs no change outside docs_paths and test_paths or with a leak finding; fix it "
                             "first: " + ", ".join(sorted(refused | set(test_rules))))
        folder = "result/agent-checks"
        number = len(list((self.artifacts / folder).glob(check_id + "-*.log"))) + 1
        result = self.run_command(checks[check_id], check_id + "-" + str(number), folder, context)
        return {"id": check_id, "exit_code": -1 if result["timed_out"] else result["exit_code"],
                "timed_out": result["timed_out"], "tail": rcf.tail(result["stdout"] + "\n" + result["stderr"], 4000),
                "log": result["log"], "test_rules": test_rules}

    # -- the review of the written result: one round per write, in the review loop group
    def review_state(self, *needed: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """The review's record and its open round, with what this try of the round recorded so far (current). needed:
        the earlier steps this one follows; a step whose input is missing fails, so nothing passes by default."""
        review = self.get()[1].get("review") or {}
        start, current = review.get("open"), review.get("current") or {}
        if not start or any(key not in current for key in needed):
            raise ValueError("The review round has no " + ", ".join(needed or ("start",)))
        return review, start

    def record_step(self, key: str, value: Any) -> None:
        review = self.get()[1]["review"]
        review["current"] = {**review.get("current", {}), key: value}
        self.update(review=review)

    def analyze_review_start(self, data: dict[str, Any]) -> dict[str, Any]:
        """Decides what this iteration of the review group does, from the run state only. done: the result gate
        decided. write: a round opens: the first, a resumed one (its stored start; its steps record again), one after
        kept findings (their brief, their lenses forced on), or the one rework round after a fixable refusal of the
        result gate (its brief in rework; its files are still in the checkout). Otherwise nothing is written: a finished
        review waits for the owner or the result gate (also a ui-workflow result). The first round gives the hypotheses
        their IDs. It never changes the checkout."""
        state = self.get()[1]
        if not (state.get("settled") or {}).get("write"):
            raise ValueError("The review works only while the result is written")
        review = state.get("review") or {}
        hypotheses = str(self.artifacts / "review" / "hypotheses.json")
        idle = {"round": review.get("round", 0), "brief": "none: nothing is written in this iteration",
                "hypotheses": hypotheses, "consistency": False, "code": False, "rework": NO_REWORK, "write": False}
        if state.get("result_check"):
            return {**idle, "done": True}
        rework = state.get("result_rework")
        start = review.get("open")
        if not start:
            outcome = review.get("outcome")
            fixing = bool(rework) and rework["round"] == review.get("round")
            if outcome in ("PASSED", "ASK") and not fixing:
                return {**idle, "done": False}
            number = review.get("round", 0) + 1
            if number == 1:
                questions = self.read("open-questions.json")["questions"]
                self.save("review/hypotheses.json", {"schema_version": 1, "hypotheses": analyze.hypothesis_ids(
                    self.read("hypotheses.json", []), questions)})
            lenses = {f["lens"] for f in review.get("kept") or []}
            if fixing:
                brief = "none: this round fixes the result gate's refusal"
            elif number > 1:
                brief = str(self.artifacts / "review" / str(number - 1) / "brief.json")
            else:
                brief = "none: this is the first round"
            start = {"round": number, "brief": brief, "hypotheses": hypotheses, "consistency": "consistency" in lenses,
                     "code": "code" in lenses, "rework": rework["brief"] if fixing else NO_REWORK}
        review.update(open=start, current={})
        self.update(review=review, stage="REVIEW")
        return {**start, "write": True, "done": False}

    def analyze_review_diff(self, data: dict[str, Any]) -> dict[str, Any]:
        """The change the reviewers read: its diff, the lines each finding may name, and the snapshot that result-check
        compares with the checkout. The result changes code when a changed file is a test or is outside the docs."""
        _, start = self.review_state()
        gates = self.gates()
        gates.clear_sandbox_leftovers()
        policy = self.policy()
        names = rcf.changed(self.cwd)
        folder = "review/" + str(start["round"]) + "/"
        patch, files = [], {}
        for name in names:
            path = self.cwd / name
            plain = path.is_file() and not path.is_symlink()
            old, is_new = gates.earlier_content(name, None)
            new = path.read_bytes() if plain else b""
            ranges: list[list[int]] = []
            if b"\0" in old + new or (path.exists() and not plain):
                patch.append("Not a text file: " + name + "\n")
            else:
                text, ranges = analyze.diff_hunks(name, old, new)
                patch.append(text or "Changed without a line of its own: " + name + "\n")
            files[name] = {"ranges": ranges, "new": is_new, "deleted": not path.exists() and not path.is_symlink()}
        code = any(rcf.matches(n, policy["test_paths"]) or not rcf.matches(n, policy["docs_paths"]) for n in names)
        diff = {"review": bool(names), "code": code, "snapshot": list(gates.snapshot())}
        patch_path = self.save(folder + "diff.patch", "".join(patch))
        index = self.save(folder + "diff.json", {"schema_version": 1, "files": files, **diff})
        self.record_step("diff", diff)
        return {"review": bool(names), "diff": str(patch_path), "index": str(index), "files": len(names), "code": code}

    def analyze_review_lenses(self, data: dict[str, Any]) -> dict[str, Any]:
        """Which lenses run. evidence and completeness always; code exactly when the result changes code; the route
        agent decides consistency alone. A lens that kept a finding in the round before runs again."""
        review, start = self.review_state("diff")
        diff = review["current"]["diff"]
        route = as_object(data.get("route"))
        wanted = route.get("consistency") if isinstance(route, dict) else None
        lenses = {"evidence": diff["review"], "completeness": diff["review"],
                  "consistency": diff["review"] and (wanted is True or start["consistency"]),
                  "code": diff["review"] and (diff["code"] or start["code"])}
        self.record_step("lenses", lenses)
        return lenses

    def analyze_review_findings(self, data: dict[str, Any]) -> dict[str, Any]:
        """Checks the findings of every selected lens and numbers the valid ones. An earlier kept finding stays kept
        unless its lens resolves it."""
        review, start = self.review_state("diff", "lenses")
        number = start["round"]
        selected = [lens for lens in analyze.LENSES if review["current"]["lenses"][lens]]
        anchors = {name: f["ranges"] for name, f in self.read("review/" + str(number) + "/diff.json")["files"].items()}
        ids = {h["id"] for h in self.read("review/hypotheses.json")["hypotheses"]}
        earlier = review.get("kept") or []
        findings: list[dict[str, Any]] = []
        refused: list[dict[str, Any]] = []
        answered: dict[str, str] = {}
        for lens in selected:
            output = as_object(data.get(lens))
            if not (isinstance(output, dict) and isinstance(output.get("findings"), list)
                    and isinstance(output.get("resolved"), list)):
                raise ValueError("The " + lens + " lens gave no findings; resume the run to repeat the review")
            prior_ids = {f["id"] for f in earlier if f["lens"] == lens}
            valid, wrong = analyze.check_findings(lens, output["findings"], anchors, ids)
            findings += valid
            refused += wrong
            answered.update({r["id"]: str(r.get("reason") or "") for r in output["resolved"]
                             if isinstance(r, dict) and r.get("id") in prior_ids})
        first = review.get("next", 1)
        findings = [{"id": "R" + str(n), "round": number, **f,
                     "status": "note" if f["severity"] == "note" else "open"} for n, f in enumerate(findings, first)]
        resolved = [{"id": i, "reason": reason[:300]} for i, reason in answered.items()]
        carried = [f for f in earlier if f["id"] not in answered]
        path = self.save("review/" + str(number) + "/findings.json",
                         {"schema_version": 1, "round": number, "findings": findings, "refused": refused,
                          "resolved": resolved, "carried": carried})
        self.record_step("next", first + len(findings))
        blocking = sum(f["severity"] == "blocking" for f in findings)
        return {"verify": bool(blocking), "blocking": blocking, "notes": len(findings) - blocking,
                "refused": len(refused), "findings": str(path)}

    def analyze_review_gate(self, data: dict[str, Any]) -> dict[str, Any]:
        """Counts the verifiers' votes and ends the round: PASSED without a kept blocking finding, else REWRITE with
        the kept findings as the brief, and after the last round ASK. A round with a failed node stays open: Archon
        fails the group, and a resume repeats the round. Its own outcome is left out: on a resume Archon still lists
        this gate's earlier failure while it runs again. So are the steps after it (REVIEW_TAIL): a failed result gate
        of an earlier iteration is not a failure of this round."""
        review, start = self.review_state("diff", "next")
        failed = sorted(str(n.get("node_id")) for n in rcf.node_outcomes() if n.get("state") == "failed"
                        and str(n.get("node_id")).startswith(REVIEW_GROUP + ".")
                        and n.get("node_id") not in (REVIEW_GATE, *REVIEW_TAIL))
        if failed:
            raise ValueError("The review round failed (" + ", ".join(failed) + "); resume the run to repeat it")
        number, current = start["round"], review["current"]
        folder = "review/" + str(number) + "/"
        record = self.read(folder + "findings.json")
        voters = []
        for n in range(1, VERIFIERS + 1):
            output = as_object(data.get("votes" + str(n)))
            voters.append(output.get("votes") if isinstance(output, dict) else None)
        findings = analyze.apply_votes(record["findings"], voters)
        kept = record["carried"] + [f for f in findings if f["status"] == "kept"]
        outcome = "PASSED" if not kept else "REWRITE" if number < REVIEW_ROUNDS else "ASK"
        self.save(folder + "findings.json", {**record, "findings": findings})
        if outcome == "REWRITE":
            self.save(folder + "brief.json", {"schema_version": 1, "round": number, "findings": [
                {k: f[k] for k in ("id", "lens", "kind", "file", "line", "hypothesis", "text")} for f in kept]})
        counts = {"kept": len(kept), "demoted": sum(f["status"] == "demoted" for f in findings),
                  "notes": sum(f["status"] == "note" for f in findings), "resolved": len(record["resolved"]),
                  "carried": len(record["carried"])}
        review.update(open=None, current={}, round=number, outcome=outcome, kept=kept, next=current["next"],
                      snapshot=current["diff"]["snapshot"],
                      rounds={**review.get("rounds", {}), str(number): {**counts, "refused": len(record["refused"])}})
        self.update(review=review)
        self.save("review/report.md", self.review_report(review))
        reason = (("No blocking finding is kept" if outcome == "PASSED" else
                   str(len(kept)) + " blocking findings are kept after round " + str(number))
                  + "; " + str(len(record["refused"])) + " findings refused")
        self.notice("review-" + str(number), "review", "review", outcome.lower(), round=number, kept=len(kept),
                    notes=counts["demoted"] + counts["notes"], refused=len(record["refused"]))
        return {"rewrite": outcome == "REWRITE", "ask": outcome == "ASK", **counts, "reason": reason}

    def review_report(self, review: dict[str, Any]) -> str:
        """review/report.md: every round's findings with their text. It stays in the run's artifacts."""
        lines = ["# Review of the analysis result", ""]
        for number in sorted(review["rounds"], key=int):
            record = self.read("review/" + number + "/findings.json")
            lines += ["## Round " + number, ""]
            lines += ["- " + status + ": " + finding_line(f)
                      for status in ("kept", "demoted", "note") for f in record["findings"] if f["status"] == status]
            lines += ["- carried, not resolved by its lens: " + finding_line(f) for f in record["carried"]]
            lines += ["- resolved " + r["id"] + ": " + " ".join(r["reason"].split()) for r in record["resolved"]]
            lines += ["- refused: " + r["lens"] + " finding " + str(r["finding"]) + " (" + ", ".join(r["codes"]) + ")"
                      for r in record["refused"]]
            lines.append("")
        return "\n".join(lines)

    def review_findings_for_owner(self, state: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The notes of every round, and the kept findings the owner accepted."""
        review = state.get("review") or {}
        notes = [f for number in sorted(review.get("rounds") or {}, key=int)
                 for f in self.read("review/" + number + "/findings.json")["findings"]
                 if f["status"] in ("note", "demoted")]
        return notes, review["kept"] if review.get("decision") == "approve" else []

    @staticmethod
    def refused_findings(review: dict[str, Any]) -> int:
        return sum(r["refused"] for r in review["rounds"].values())

    def analyze_review_end(self, data: dict[str, Any]) -> dict[str, Any]:
        """After the review, in each iteration that is not done: ask, when a review that ended in ASK has not asked the
        owner yet (the wait ends the iteration); check, when the review passed or the owner was asked, so the result
        gate decides (with the owner's answer from the iteration before). Neither after a REWRITE. The owner's ask
        (.shared/ask.py) has counts, never finding text; its full detail is the existing report (review/report.md or
        ui/report.md), which nothing posts."""
        review = self.get()[1].get("review") or {}
        outcome = review.get("outcome")
        if review.get("open") or outcome not in ("PASSED", "ASK", "REWRITE"):
            raise ValueError("The review has no result")
        kept = len(review["kept"])
        number = review.get("round", 0)
        if outcome == "REWRITE":
            return {"ask": False, "check": False, "attention": "", "kept": kept, "reason": "The result is written again"}
        if outcome == "PASSED" or review.get("asked") == number:
            return {"ask": False, "check": True, "attention": "", "kept": kept,
                    "reason": "No blocking finding is kept" if outcome == "PASSED" else "The owner answered"}
        review["asked"] = number
        self.update(review=review)
        if review.get("ui"):
            numbers = ui_workflow.counts(self.ui_inventory())
            attention = ask.ask_text(
                "An analysis run of a UI-workflow question wrote observations into its result file in the run's "
                "checkout, " + self.policy()["ui_workflow"]["result_path"] + ". Nothing is committed or published yet. "
                "Approve to run the result gate on the file as written: all its rules still apply, and a draft PR, if "
                "the policy opens one, holds counts and the observations' IDs, grades, gap kinds and conflicts only. "
                "Reject to withhold the file. An edit of the file is refused. Your text is recorded, not executed.",
                [str(numbers["new"]) + " observations are new and " + str(numbers["updated"]) + " updated; "
                 + str(numbers["open"]) + " are graded ? and " + str(numbers["conflicts"]) + " have a conflict. Their "
                 "IDs, grades and conflicts are in the full detail."], [],
                detail=ask.artifact_detail("ui/report.md")["detail"])
            return {"ask": True, "check": False, "attention": attention, "kept": 0,
                    "reason": "The owner reviews the observations"}
        attention = ask.ask_text(
            "The review of an analysis result keeps " + str(kept) + " blocking findings after its last round. Nothing "
            "is committed or published yet. Approve to run the result gate on the change as written: all its rules "
            "still apply, and a draft PR, if the policy opens one, holds their count only. Reject to withhold the "
            "change. Your text is recorded, not executed.", ["The findings are in the full detail."], [],
            detail=ask.artifact_detail("review/report.md")["detail"])
        return {"ask": True, "check": False, "attention": attention, "kept": kept, "reason": "The owner decides"}

    def review_refusal(self, decision: Any) -> str:
        """Why the review does not let result-check commit: "" for a passed review, or one the owner approved, of the
        change as it is in the checkout now. Records the owner's answer. Without an answer of the owner the gate fails,
        and review-end asks again when the run resumes."""
        review = self.get()[1].get("review") or {}
        outcome = review.get("outcome")
        if review.get("open") or outcome not in ("PASSED", "ASK"):
            return "The result has no finished review"
        if outcome == "ASK":
            answer = as_object(decision)
            decision = answer.get("decision") if isinstance(answer, dict) else None
            if decision not in ("approve", "reject"):
                review.pop("asked", None)
                self.update(review=review)
                raise ValueError("The review has no answer from the owner; resume the run to ask again")
            review.update(decision=decision, owner_text=str(answer.get("text") or ""))
            self.update(review=review)
            if decision == "reject":
                return "The owner did not approve the result with its kept review findings"
        if list(self.gates(self.context()).snapshot()) != review["snapshot"]:
            return "The change is not the one the review read"
        return ""

    def question_key(self) -> str:
        saved = self.read("request.json", {})
        return analyze.question_key(saved.get("issue"), saved.get("request", ""))

    def tracked_changes(self) -> list[str]:
        return [line for line in rcf.git(self.cwd, "status", "--porcelain=v1", "--untracked-files=no").splitlines() if line]

    def fresh_base(self) -> dict[str, Any]:
        """Before the result agent writes: fetch the target branch and fast-forward the run's branch to it, so the
        result builds on the target as it is now. Only a fast-forward of a branch that has no commit of its own and no
        tracked change; never a rebase, never a rewrite. When the branch moved, the coverage check runs again and is
        the run's coverage before. A failed fetch or fast-forward keeps the old base: fresh is false, with the reason.
        publish refuses a base that is not fresh."""
        context = self.context()
        remote, branch = self.target_of(context)
        head = rcf.git(self.cwd, "rev-parse", "HEAD")
        record: dict[str, Any] = {"schema_version": 1, "fresh": False, "moved": False, "target_sha": "", "head_before": head,
                                  "coverage_before": None, "reason": "", "checked_at": rcf.now()}
        ref = "refs/remotes/" + remote + "/" + branch
        fetched = self.gates(context).fetch_branch(remote, branch, ref, FETCH_SECONDS)
        if fetched["exit_code"] != 0:
            record["reason"] = "Fetching " + branch + " from " + remote + " failed; the run keeps its base"
            return record
        target = rcf.git(self.cwd, "rev-parse", "--verify", ref + "^{commit}")
        record["target_sha"] = target
        if self.tracked_changes():
            record["reason"] = "The checkout has tracked changes; the run keeps its base"
        elif rcf.execute(["git", "merge-base", "--is-ancestor", head, target], self.cwd)["exit_code"] != 0:
            record["reason"] = "The run's branch has commits of its own; the run keeps its base"
        elif head != target and rcf.execute(["git", "merge", "--ff-only", "-q", target], self.cwd)["exit_code"] != 0:
            record["reason"] = "The fast-forward to " + branch + " failed; the run keeps its base"
        else:
            record.update(fresh=rcf.git(self.cwd, "rev-parse", "HEAD") == target, moved=head != target,
                          reason="The run builds on " + branch + " as fetched")
        if record["moved"]:
            record["coverage_before"] = self.coverage("settle", context)
        return record

    def coverage_before(self, state: dict[str, Any]) -> dict[str, Any]:
        """The coverage before the result: preflight's, or the count on the fresh base when settle moved the branch."""
        fresh = state.get("fresh_base") or {}
        if fresh.get("moved"):
            return fresh.get("coverage_before") or {}
        return (state.get("context") or {}).get("coverage_before") or {}

    def refused_ids(self, gates: rcf.Gates, names: list[str]) -> int:
        """How many item IDs the change introduces that are not of this run's new_id. An ID is looked for at the start
        of the names and headings of the changed docs files; it is new when no docs file at HEAD has it there."""
        policy = self.policy()
        template = policy.get("new_id")
        if not template:
            return 0
        pattern = analyze.item_id_pattern(template)
        new: set[str] = set()
        for name in names:
            if (not rcf.matches(name, policy["docs_paths"])
                    or rcf.matches(name, policy["test_paths"] + (policy.get("generated_paths") or []))):
                continue
            path = self.cwd / name
            content = path.read_bytes() if path.is_file() and not path.is_symlink() else b""
            new |= analyze.item_ids(pattern, name, content.decode("utf-8", errors="replace"))
        for name in rcf.git(self.cwd, "ls-tree", "-r", "-z", "--name-only", "HEAD").split("\0"):
            if new and name and rcf.matches(name, policy["docs_paths"]):
                content = gates.earlier_content(name, None)[0]
                new -= analyze.item_ids(pattern, name, content.decode("utf-8", errors="replace"))
        key = self.question_key()
        return sum(not analyze.valid_new_id(template, key, item_id) for item_id in new)

    def result_changes(self, gates: rcf.Gates, own: str) -> tuple[list[str], list[str], set[str], list[dict[str, Any]]]:
        """The files the result agent changed, the problems of its change (scope, generated files, item IDs, test,
        grade markers, notes and notes_dir), their PROBLEM_CODES, and the leak findings: the deny lists, paths and
        e-mail addresses (rcf-deliver's diff filter) and raw data in any added line, and in a test also any name of the
        data folder (the test must run without it). A test that names a docs path or a Markdown file is refused: it
        must check code on synthetic bytes, not the docs' wording. own is the notes file settle named."""
        policy = self.policy()
        names = rcf.changed(self.cwd)
        problems = []
        problem_codes: set[str] = set()
        if not names:
            problems.append("The result agent changed nothing")
            problem_codes.add("empty")
        outside = [n for n in names if not rcf.matches(n, policy["docs_paths"] + policy["test_paths"])]
        if outside:
            problems.append(str(len(outside)) + " changed files are outside docs_paths and test_paths")
            problem_codes.add("scope")
        generated = [n for n in names if rcf.matches(n, policy.get("generated_paths") or [])]
        if generated:
            problems.append(str(len(generated)) + " changed files are generated files (generated_paths); a tool writes "
                            "them, never a result")
            problem_codes.add("generated")
        refused = self.refused_ids(gates, names)
        if refused:
            problems.append(str(refused) + " new item IDs do not match new_id")
            problem_codes.add("new_id")
        tests = [n for n in names if rcf.matches(n, policy["test_paths"])]
        if names and not tests:
            problems.append("The change has no test in test_paths")
            problem_codes.add("test")
        changes = gates.round_changes(None)
        leaks = {f["file"]: set(f["reasons"]) for f in leakguard.scan_diff(changes, gates.terms(), literals=gates.literals())}
        manifest = self.read("manifest.json")
        data_paths, data_files = analyze.data_file_names(manifest)
        data_paths |= {str(self.data_dir()), policy["data_env"]}
        # The notes name each evidence file by its path in the data folder. A deep path with mixed-case names
        # (decompiled sources) looks like base64, so the base64 check sees the line without the manifest's exact
        # paths. Every other check sees the whole line, and base64 anywhere else on it is still found.
        evidence = sorted({f["path"] for f in manifest["files"]}, key=len, reverse=True)
        raw_codes = tuple(c for c in DATA_CODES if c != "base64")
        added_docs: dict[str, list[list[str]]] = {}
        docs_readers = 0
        for name, added, _ in changes:
            codes = leaks.setdefault(name, set())
            if isinstance(added, bytes):
                codes.add("binary")
                continue
            if added is None:
                continue
            for line in added.splitlines():
                codes.update(leakguard.scan_text(line, [], raw_codes))
                codes.update(leakguard.scan_text(leakguard.mask_literals(line, evidence), [], ("base64",)))
            if name in tests and analyze.names_data_file(added, data_paths, data_files):
                codes.add("data_name")
            if name in tests and analyze.reads_docs(added, policy["docs_paths"], policy.get("notes_path", ""),
                                                    policy.get("notes_dir", "")):
                docs_readers += 1
            elif name not in tests and rcf.matches(name, policy["docs_paths"]):
                # The marker rule reads whole Markdown blocks, so it needs the file, not only its added lines.
                earlier, _ = gates.earlier_content(name, None)
                path = self.cwd / name
                content = path.read_bytes() if path.is_file() and not path.is_symlink() else b""
                added_docs[name] = analyze.fact_blocks(earlier.decode("utf-8", errors="replace"),
                                                       content.decode("utf-8", errors="replace"))
        if docs_readers:
            problems.append(str(docs_readers) + " tests name a docs path or a Markdown file; a test checks code on "
                            "synthetic bytes, never the docs")
            problem_codes.add("test")
        if names:
            if "notes_dir" in policy:
                # names holds deletions and both ends of a move; a problem never names another file.
                folder = policy["notes_dir"]
                others = sum(n.startswith(folder + "/") and n != own for n in names)
                if not any(n == own and is_new for n, _, is_new in changes):
                    problems.append("The notes file " + own + " is not new; a result adds its own notes file")
                    problem_codes.add("notes")
                if others:
                    problems.append(str(others) + " other files changed in notes_dir " + folder
                                    + "; a result adds only its own notes file")
                    problem_codes.add("notes")
            path = self.cwd / own
            try:
                notes = path.read_text(encoding="utf-8") if path.is_file() and not path.is_symlink() else None
            except (OSError, UnicodeError):
                notes = None
            candidates = self.read("candidates.json", {"candidates": []})["candidates"]
            facts = analyze.fact_problems(candidates, added_docs, notes, own)
            problems += facts
            if facts:
                problem_codes.add("facts")
        return names, problems, problem_codes, [{"file": n, "reasons": sorted(c)} for n, c in sorted(leaks.items()) if c]

    def keep_copies(self, names: list[str], folder: str) -> None:
        """A copy of the agent's files in the run's artifacts before the gate takes them out of the checkout."""
        for name in names:
            path = self.cwd / name
            if path.is_file() and not path.is_symlink():
                copy = self.artifacts / folder / name
                copy.parent.mkdir(parents=True, exist_ok=True)
                copy.write_bytes(path.read_bytes())

    def analyze_result_check(self, data: dict[str, Any]) -> dict[str, Any]:
        """The gate of the result: a passed review (or one the owner approved) of exactly this change, only paths in
        docs_paths and test_paths, no generated file, no new item ID outside new_id, at least one test and no test that reads the docs, a grade marker on every docs line that records a
        finding, every finding with its location and evidence files in the notes file (with notes_dir a new file, the
        only change in that folder), nothing the leak filter finds, and every check and the coverage check pass with
        the change in place. Then one commit with the
        automation identity on the run's branch; no push. Otherwise the change leaves the checkout (a copy stays in
        the run's artifacts) and nothing is confirmed. A first refusal whose every code is in FIXABLE_CODES is not
        final: REWORK records it (result_rework), leaves the files the rework round continues from in the checkout, and
        the review group opens that one round. Any decision after it is final."""
        state = self.get()[1]
        if state.get("result_check"):
            return state["result_check"]
        rework = state.get("result_rework")
        if rework and rework["round"] == (state.get("review") or {}).get("round"):
            return rework["result"]
        context = self.context()
        settled = state.get("settled") or {}
        gates = self.gates(context)
        gates.clear_sandbox_leftovers()
        ui = self.ui()
        unreviewed = self.review_refusal(data.get("decision"))
        if unreviewed:
            names, problems, problem_codes, leaks = rcf.changed(self.cwd), [unreviewed], {"review"}, []
        elif ui:
            names, problems, problem_codes, leaks = self.ui_result_changes(gates)
        else:
            names, problems, problem_codes, leaks = self.result_changes(gates, settled["notes_path"])
        status, commit, failing, coverage, codes = "REFUSED", "", [], None, []
        if problems or leaks:
            found = problem_codes | {r for f in leaks for r in f["reasons"]}
            codes = sorted(c for c in found if c in REFUSED_CODES)
            reason = "; ".join(problems + ([str(len(leaks)) + " files withheld by the leak filter"] if leaks else []))
            if not ui and not rework and found <= set(FIXABLE_CODES):
                return self.send_back(gates, names, problems, sorted(found), leaks, reason)
        else:
            checks = self.run_checks("result/checks")
            coverage = None if ui else self.coverage("result/checks")
            failing = [c["id"] for c in checks if c["exit_code"] != 0] + ([] if coverage or ui else ["coverage"])
            if failing:
                status, reason = "UNCONFIRMED", "With the change in place, these checks fail: " + ", ".join(failing)
            else:
                subject = self.title(settled)
                rcf.git(self.cwd, "add", "-A", "--", *names)
                try:
                    commit = gates.signed_commit(subject)
                    status, reason = "COMMITTED", "The change passed every check and is committed"
                except rcf.CommitRejected:
                    rcf.git(self.cwd, "reset", "-q")
                    status, reason = "UNCONFIRMED", rcf.REJECTED
        if status != "COMMITTED":
            self.keep_copies(names, "result/withheld")
            rcf.git(self.cwd, "reset", "-q")
            for name in names:
                gates.restore(name)
        if rcf.changed(self.cwd):
            raise ValueError("The checkout is not clean after the result gate")
        confirmed = settled.get("candidates", 0) if status == "COMMITTED" else 0
        result = {"status": status, "commit": commit, "confirmed": confirmed, "files": len(names), "failing": failing,
                  "covered": coverage["covered"] if coverage else -1, "total": coverage["total"] if coverage else -1,
                  "reason": reason[:600]}
        self.save("result-check.json", {**result, "codes": codes, "names": names, "problems": problems, "leaks": leaks})
        self.update(result_check=result, result_codes=codes, stage=status)
        self.notice("result-check", "result-check", "result-check", status.lower(), outcome=status.lower(),
                    confirmed=confirmed, files=len(names))
        return result

    def send_back(self, gates: rcf.Gates, names: list[str], problems: list[str], codes: list[str],
                  leaks: list[dict[str, Any]], reason: str) -> dict[str, Any]:
        """The one rework round of the run: keeps a copy of the refused files, writes the brief for the result agent
        (codes, problem lines, file names and leak reason codes; never matched text) and records result_rework, so a
        re-run returns the same REWORK. Then only the left_out files leave the checkout: the round continues from the
        in_checkout files where they are."""
        policy = self.policy()
        self.keep_copies(names, REWORK_COPIES)
        allowed, generated = policy["docs_paths"] + policy["test_paths"], policy.get("generated_paths") or []
        in_checkout = [n for n in names if rcf.matches(n, allowed) and not rcf.matches(n, generated)
                       and (self.artifacts / REWORK_COPIES / n).is_file()]
        left_out = [n for n in names if n not in in_checkout]
        number = self.get()[1]["review"]["round"]
        record = {"schema_version": 1, "round": number, "codes": codes, "problems": problems,
                  "leaks": [{"file": f["file"], "reasons": f["reasons"]} for f in leaks]}
        self.save("result/rework/refusal.json", {**record, "names": names})
        brief = self.save("result/rework/brief.json", {**record, "in_checkout": in_checkout, "left_out": left_out})
        result = {"status": "REWORK", "commit": "", "confirmed": 0, "files": len(names), "failing": [], "covered": -1,
                  "total": -1, "reason": reason[:600]}
        self.update(result_rework={"round": number, "codes": codes, "brief": str(brief), "result": result})
        rcf.git(self.cwd, "reset", "-q")
        for name in left_out:
            gates.restore(name)
        if rcf.changed(self.cwd) != in_checkout:
            raise ValueError("The checkout does not hold exactly the files of the rework round")
        self.notice("result-rework", "result-rework", "result-check", "rework", codes=codes)
        return result

    def ui_result_changes(self, gates: rcf.Gates) -> tuple[list[str], list[str], set[str], list[dict[str, Any]]]:
        """result_changes of a ui-workflow question: the one change is the result file, and it passes
        ui_workflow.validate against HEAD (after the fresh base), the admitted roots' manifests and the IDs this run
        assigned. The file holds the vendor mapping by design, so the added-line leak filter of a protocol result does
        not apply to it; verify scanned every field before an observation entered the inventory."""
        path = self.policy()["ui_workflow"]["result_path"]
        names = rcf.changed(self.cwd)
        if not names:
            return names, ["The result file was not written"], {"empty"}, []
        if names != [path]:
            return names, [str(len([n for n in names if n != path])) + " changed files are not the result file"], {"scope"}, []
        target = self.cwd / path
        try:
            doc = ui_workflow.parse(target.read_bytes() if target.is_file() and not target.is_symlink() else b"")
        except ValueError:
            return names, ["The result file is not a UI-workflow result"], {"ui_shape"}, []
        found = ui_workflow.validate(doc, self.ui_head(), self.manifests(), self.ui_inventory()["new"])
        codes = {f["rule"] for f in found}
        return names, ["The result file breaks " + ", ".join(sorted(codes))] if found else [], codes, []

    # -- end of run
    def analyze_finish(self, data: dict[str, Any]) -> dict[str, Any]:
        """Runs after success and failure (trigger_rule all_done): ends every session that is still open (rcf-bench's
        finish: after steps, CANCELLED, copy, job folder, bench lock), removes the run's podman volume, the static
        lane's MCP configuration and the agents' read denials. Every part is tried; then a failed part, or a failed
        node of the run, fails finish."""
        errors: list[str] = []
        done: list[str] = []
        try:
            state = self.get()[1]
        except ValueError:
            state = {}
        loops = state.get("loops") or {}
        for key in sorted(loops, key=int):
            if not loops[key].get("planned"):
                continue
            try:
                gates = self.bench(int(key), create=False)
                if gates.get()[1].get("started"):
                    gates.bench_finish({})
                    done.append("session " + key)
            except (ValueError, OSError) as exc:
                errors.append("session " + key + ": " + str(exc))
        try:
            if self.remove_volume():
                done.append("volume")
        except ValueError as exc:
            errors.append("volume: " + str(exc))
        removed = self.remove_rea_config()
        try:
            removed += self.gates(state.get("context") or {}).remove_denials()
        except (ValueError, OSError) as exc:
            errors.append("denials: " + str(exc))
        result = {"stage": state.get("stage"), "done": done, "errors": errors, "removed": removed,
                  "failed_nodes": [str(n.get("node_id")) for n in rcf.failed_nodes()]}
        self.save("finish.json", result)
        if state.get("context"):
            self.update(finished=result)
        if errors:
            raise ValueError("Finish could not clean up: " + "; ".join(errors)[:800]
                             + ". Check the jobs folder, the bench lock and the podman volume by hand"
                             + bench_gates.kept_text(self.kept_jobs(state)))
        self.fail_for_failed_node([])
        return result

    def remove_volume(self) -> bool:
        """The run's podman volume goes. True when there was one."""
        podman = self.podman or shutil.which("podman")
        if not podman:
            return False
        exists = rcf.execute([podman, "volume", "exists", self.volume()], self.cwd, PODMAN_SECONDS)
        if exists["exit_code"] == 1:
            return False
        if exists["exit_code"] != 0:
            raise ValueError("podman cannot tell whether the run's volume exists")
        if rcf.execute([podman, "volume", "rm", "--force", self.volume()], self.cwd, PODMAN_SECONDS)["exit_code"] != 0:
            raise ValueError("Removing the run's podman volume failed")
        return True

    def kept_jobs(self, state: dict[str, Any]) -> list[str | None]:
        """Per planned session, the job folder that its finish left on the bench host without a copy (job ID, else
        empty)."""
        kept = []
        loops = state.get("loops") or {}
        for key in sorted(loops, key=int):
            if loops[key].get("planned"):
                try:
                    kept.append((self.bench(int(key), create=False).get()[1].get("finished") or {}).get("kept_job"))
                except (ValueError, OSError):
                    continue  # finish names a session whose state cannot be read
        return kept

    def fail_for_failed_node(self, kept: list[str | None]) -> None:
        """Fails for the run's first failed node, and warns of the job folders that finish kept (job IDs)."""
        failed = rcf.failed_nodes()
        if failed:
            first = failed[0]
            raise ValueError("Node " + str(first.get("node_id")) + " failed: " + str(first.get("error", "no error text"))[:400]
                             + ". Fix the cause, then resume: " + rcf.continue_command("resume", self.run_id)
                             + ". Or end it: archon workflow abandon " + self.run_id + bench_gates.kept_text(kept))

    # -- publication
    def title(self, settled: dict[str, Any]) -> str:
        """The result commit's subject and the PR's title, built by the outbound allowlist."""
        if self.ui():
            return leakguard.build(UI_TITLE, {}, *self.outbound_scan())
        return leakguard.build(TITLE, {"candidates": settled.get("candidates", 0)}, *self.outbound_scan())

    def pr_text(self, state: dict[str, Any]) -> tuple[str, str]:
        """The result PR's title and body, built by the outbound allowlist (leakguard.compose) from fixed templates,
        the status, counts, the issue number, and for a ui-workflow question the run's observation IDs, grades, gap
        kinds and conflicts. Any other value withholds it (leakguard.Withheld). The last line closes the issue only
        for a complete result: committed, nothing open."""
        checked, settled = state.get("result_check") or {}, state.get("settled") or {}
        issue = (state.get("request") or {}).get("issue") or 0
        status = checked.get("status", "")
        if self.ui():
            numbers = ui_workflow.counts(self.ui_inventory())
            parts = [(BODY["ui-intro"], {}), (BODY["ui-rows"], {"status": status, **numbers}),
                     *ui_workflow.outbound(self.ui_inventory()), (BODY["ui-note"], {})]
            complete = status == "COMMITTED" and numbers["open"] == 0
        else:
            before = self.coverage_before(state)
            after = checked.get("total", -1) >= 0
            tests = [n for n in self.read("result-check.json", {"names": []}).get("names") or []
                     if rcf.matches(n, self.policy()["test_paths"])]
            parts = [(BODY["intro"], {}), (BODY["rows"], {
                "status": status, "confirmed": checked.get("confirmed", 0), "covered_before": before.get("covered"),
                "total_before": before.get("total"), "covered_after": checked.get("covered") if after else None,
                "total_after": checked.get("total") if after else None, "open": settled.get("open", 0),
                "tests": len(tests)})]
            review = state.get("review") or {}
            if review.get("rounds"):
                notes, _ = self.review_findings_for_owner(state)
                parts.append((BODY["review"], {"rounds": review["round"], "kept": len(review["kept"]),
                                               "notes": len(notes), "refused": self.refused_findings(review)}))
            complete = status == "COMMITTED" and settled.get("open", 0) == 0
        parts.append((BODY["ready" if analyze.publication_ready(self.policy()) else "draft"], {}))
        if isinstance(issue, int) and not isinstance(issue, bool) and issue > 0:
            parts.append((BODY["fixes" if complete else "refs"], {"issue": issue}))
        return self.title(settled), leakguard.compose(parts, *self.outbound_scan()) + "\n"

    def analyze_publish(self, data: dict[str, Any]) -> dict[str, Any]:
        """After finish. publication local, or no committed result: nothing leaves the machine (KEPT_LOCAL, SKIPPED).
        publication pull-request and a committed result: push the run's branch without force and open a draft PR to
        the target branch, only when the commit is HEAD, the checkout has no tracked change, the base was fresh and
        the target has not moved since, every commit after the target carries the automation signature, the branch is
        a result branch, this run holds its lock (the repository's, or its topic), and the title, body and commit
        messages pass the outbound leak filter. A run that no longer holds the repository's lock (an earlier publish
        pass of a resumed run released it) takes it back by compare-and-set when nothing live excludes it, then checks
        the open result PRs again; a topic run takes its topic and checks them every time. A topic run records its PR's
        scope before the push. Any refusal pushes nothing
        (NOT_PUBLISHED, with the reason). Then the lock is released. Never a merge, never ready: with
        publication_ready, ready_due hands an opened PR to analyze_ready."""
        try:
            state = self.get()[1]
        except ValueError:
            state = {}
        context = state.get("context") or {}
        checked = state.get("result_check") or {}
        mode = analyze.publication(context.get("analyze") or {})
        result: dict[str, Any] = {"status": "SKIPPED", "mode": mode, "branch": "", "commit": checked.get("commit", ""),
                                  "target_sha": "", "pr_url": "", "reason": "", "leaks": []}
        if not context or checked.get("status") != "COMMITTED":
            result["reason"] = "No committed result"
        elif mode != "pull-request":
            result.update(status="KEPT_LOCAL", reason="The policy keeps the result on the run's local branch")
        else:
            result.update(self.publish_result(state, context, checked))
        if state.get("lock"):
            # Held until the PR exists, so the next run's preflight sees the open result PR. A run that never reaches
            # publish leaves the lock to a later run, which takes it over once this run has ended.
            result["lock"] = self.release_lock()
        if (state.get("lock_step") or {}).get("entries"):
            result["topic_lock"] = self.release_topic()
        result["ready_due"] = result["status"] == "PR_OPEN" and analyze.publication_ready(context.get("analyze") or {})
        if context:
            self.save("publication.json", result)
            self.update(publication={k: result[k] for k in ("status", "branch", "pr_url")})
            if result["status"] in ("PR_OPEN", "NOT_PUBLISHED"):
                pr = re.search(r"/pull/(\d+)$", result["pr_url"])
                name, values = (("publish-refused", {}) if result["status"] != "PR_OPEN" else
                                ("publish-open", {"pr": int(pr.group(1))}) if pr else ("publish-open-unnumbered", {}))
                self.notice("publish", name, "publish", result["status"].lower(), **values)
        return {"status": result["status"], "pr_url": result["pr_url"], "reason": result["reason"][:600],
                "ready_due": result["ready_due"]}

    def analyze_ready(self, data: dict[str, Any]) -> dict[str, Any]:
        """After publish, with publication_ready: apply the ready rule (rcf.pr_ready, through rcf.settle_pr_ready) to
        the result PR publish opened. It waits up to ci_wait_seconds for the checks of the result commit, as
        ci_checks says, and marks the PR ready only when the rule says GREEN; anything else leaves it a draft, with
        the reasons in publication.json. The node passes in every case, and it never merges."""
        context = self.context()
        saved = self.read("publication.json", {}) or {}
        url, commit = saved.get("pr_url"), saved.get("commit")
        if saved.get("ready_due") is not True or not url or not commit:
            return {"status": "SKIPPED", "draft": True, "reasons": ["not-due"]}
        _, target = self.target_of(context)
        settled = rcf.settle_pr_ready(self.cwd, url, target, commit, context.get("ci_checks", True),
                                      context.get("ci_wait_seconds", rcf.CI_WAIT_DEFAULT),
                                      clock=lambda: self.clock().timestamp(), sleep=self.sleep,
                                      branch_prefix=RUN_BRANCH_PREFIX)
        verdict = settled["verdict"]
        draft = settled["draft"] is not False
        ready = {"status": verdict["state"], "reasons": verdict["reasons"], "draft": draft,
                 "failed": rcf.check_names(verdict["failed"]), "unfinished": rcf.check_names(verdict["unfinished"])}
        if settled["draft_error"]:
            ready["draft_error"] = settled["draft_error"]
        self.save("publication.json", {**saved, "ready": ready})
        _, state = self.get()
        self.update(publication={**(state.get("publication") or {}),
                                 "ready": {k: ready[k] for k in ("status", "reasons", "draft")}})
        if draft:
            self.notice("ready", "ready-draft", "ready", verdict["state"].lower(),
                        reasons=[r for r in verdict["reasons"] if r in rcf.READY_REASONS] or ["not-marked"])
        else:
            self.notice("ready", "ready-marked", "ready", verdict["state"].lower())
        return {"status": verdict["state"], "draft": draft, "reasons": verdict["reasons"]}

    def publish_result(self, state: dict[str, Any], context: dict[str, Any], checked: dict[str, Any]) -> dict[str, Any]:
        def refuse(reason: str, **extra: Any) -> dict[str, Any]:
            return {"status": "NOT_PUBLISHED", "reason": reason + "; nothing was pushed", **extra}
        remote, target_branch = self.target_of(context)
        fresh = state.get("fresh_base") or {}
        failed = [str(n.get("node_id")) for n in rcf.failed_nodes()]
        if failed or (state.get("finished") or {}).get("errors"):
            return refuse("A node of the run failed (" + ", ".join(failed[:5]) + ")" if failed else "Finish failed")
        head = rcf.git(self.cwd, "rev-parse", "HEAD")
        branch = rcf.git(self.cwd, "rev-parse", "--abbrev-ref", "HEAD")
        if checked.get("commit") != head:
            return refuse("The result commit is not HEAD", branch=branch)
        if self.tracked_changes():
            return refuse("The checkout has tracked changes", branch=branch)
        if branch in ("HEAD", target_branch) or not branch.startswith(RUN_BRANCH_PREFIX):
            return refuse("The checkout is not on the run's result branch", branch=branch)
        if not fresh.get("fresh") or not fresh.get("target_sha"):
            return refuse("The result was not built on a fresh base (" + str(fresh.get("reason") or "not recorded")
                          + ")", branch=branch)
        step = state.get("lock_step") or {}
        if step.get("entries") or not self.holds_lock():
            # A resumed run: an earlier publish pass released the lock, and the gates that took it do not run again.
            # While it was free another run may have opened a result PR, so the check comes after the take. A topic
            # run takes and checks every time; taking a topic it holds changes nothing for others.
            problems = self.take_and_check(step)
            if problems:
                return refuse(problems[0], branch=branch)
        recorded = fresh["target_sha"]
        gates = self.gates(context, base_sha=recorded)
        ref = "refs/remotes/" + remote + "/" + target_branch
        if gates.fetch_branch(remote, target_branch, ref, FETCH_SECONDS)["exit_code"] != 0:
            return refuse("Fetching " + target_branch + " from " + remote + " failed", branch=branch)
        target = rcf.git(self.cwd, "rev-parse", "--verify", ref + "^{commit}")
        if target != recorded:
            return {"status": "NOT_PUBLISHED", "reason": TARGET_MOVED, "branch": branch, "target_sha": target}
        if rcf.execute(["git", "merge-base", "--is-ancestor", recorded, head], self.cwd)["exit_code"] != 0 \
                or not rcf.git(self.cwd, "rev-list", recorded + "..HEAD"):
            return refuse("The result commit does not follow the target", branch=branch, target_sha=target)
        unsigned = gates.unverified(target)
        if unsigned:
            return refuse(str(len(unsigned)) + " commits after the target lack the automation signature", branch=branch,
                          target_sha=target)
        try:
            title, body = self.pr_text(state)
        except leakguard.Withheld as exc:
            return refuse("The outbound allowlist withheld the PR (" + ", ".join(exc.codes) + ")", branch=branch,
                          target_sha=target, leaks=[{"field": "body", "reasons": list(exc.codes)}])
        commits = rcf.git(self.cwd, "log", "--format=%s%n%b", target + "..HEAD")
        leaks = leakguard.scan_outbound({"title": title, "body": body, "commits": commits}, gates.terms(), gates.allow(),
                                        gates.literals())
        if leaks:
            return refuse("The outbound leak filter withheld the PR (" + ", ".join(
                x["field"] + ": " + "/".join(x["reasons"]) for x in leaks) + ")", branch=branch, target_sha=target,
                leaks=leaks)
        try:
            repo = rcf.forge_repository(self.cwd, remote)
            rcf.check_forge_actor(self.cwd, repo)  # before the push, which a typed pr.create follows
        except ValueError as exc:
            return refuse(str(exc), branch=branch, target_sha=target)
        host, problem = rcf.forge_remote_problem(self.cwd, remote)
        if problem:
            return refuse(problem, branch=branch, target_sha=target)
        self.save("pr-body.md", body)
        scope = ({"scope_record": self.write_pr_scope(branch, step["entries"], step["question"])}
                 if step.get("entries") else {})
        push = rcf.forge_execute(["git", "push", remote, "HEAD:refs/heads/" + branch], self.cwd, timeout=300, host=host)
        if push["exit_code"] != 0:
            return refuse("The push was refused", branch=branch, target_sha=target, **scope)
        try:
            url = rcf.forge_call(self.cwd, repo, "pr.create", {"repo": repo, "headRepo": repo, "head": branch,
                                 "headRevision": head, "base": target_branch, "title": title, "body": body,
                                 "draft": True})["pr"]["url"]
        except ValueError as exc:
            return {"status": "NOT_PUBLISHED", "branch": branch, "target_sha": target, **scope,
                    "reason": "The branch was pushed, but opening the draft PR failed; open it by hand or delete the "
                              "branch (" + str(exc)[:300] + ")"}
        unrecorded = ("; its scope record could not be written, so it stops every topic run until it is merged or closed"
                      if scope and scope["scope_record"] != "written" else "")
        return {"status": "PR_OPEN", "branch": branch, "target_sha": target, "pr_url": url, **scope,
                "reason": "A draft PR to " + target_branch + " is open" + unrecorded}

    def search_notes(self, state: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
        """The search notes of every verified loop, in loop order, and how many records say that notes were left out."""
        loops = [self.read("loops/" + number + "/hypotheses.json", {})
                 for number in sorted(state.get("loops") or {}, key=int)]
        return ([note for loop in loops for note in loop.get("notes", [])],
                sum("note" in d or d.get("item") == "notes" for loop in loops for d in loop.get("dropped", [])))

    def review_report_block(self, state: dict[str, Any]) -> list[str]:
        """The review in report.md, with the notes: local, so unfiltered."""
        review = state.get("review") or {}
        if not review.get("rounds"):
            return []
        notes, accepted = self.review_findings_for_owner(state)
        lines = ["## Review", "", "- Rounds: " + str(review["round"]) + ", outcome: " + review["outcome"]
                 + ", kept: " + str(len(review["kept"])) + ", refused: " + str(self.refused_findings(review))
                 + ", owner decision: " + str(review.get("decision") or "none"),
                 "- Every finding: review/report.md"]
        if review.get("owner_text"):
            lines.append("- Owner's text: " + " ".join(review["owner_text"].split()))
        lines += ["- Note: " + finding_line(f) for f in notes]
        lines += ["- Accepted by the owner: " + finding_line(f) for f in accepted]
        return lines + [""]

    def analyze_result(self, data: dict[str, Any]) -> dict[str, Any]:
        """The run's result from the run state: ok for a commit, for open questions only (nothing confirmed, after at
        least one verified loop), and for a change that the checks did not confirm. A run whose loops ended before
        any loop was verified (its lanes failed twice) is INCOMPLETE. Writes report.md into the run's artifacts."""
        try:
            state = self.get()[1]
        except ValueError:
            state = {}
        self.fail_for_failed_node(self.kept_jobs(state))
        checked = state.get("result_check") or {}
        settled = state.get("settled") or {}
        context = state.get("context") or {}
        lock_step = state.get("lock_step") or {}
        if not context:
            problems = (self.read("preflight.json", {}) or {}).get("problems") or ["the run was not initialized"]
            status, reason = "PREFLIGHT", "Preflight: " + "; ".join(problems)[:600]
        elif lock_step.get("ready") is False:
            status, reason = "LOCKED", "Lock: " + "; ".join(lock_step["problems"])[:600]
        elif checked:
            status, reason = checked["status"], checked["reason"]
        elif settled and any(loop.get("verified") for loop in (state.get("loops") or {}).values()):
            status, reason = "OPEN", "Nothing confirmed: " + settled.get("reason", "")
        elif settled:
            status, reason = "INCOMPLETE", "Nothing was analysed: " + settled.get("reason", "")
        else:
            status, reason = "INCOMPLETE", "The analysis did not reach its result"
        publication = state.get("publication") or {}
        if (status == "COMMITTED" and analyze.publication(context.get("analyze") or {}) == "pull-request"
                and publication.get("status") != "PR_OPEN"):
            published = self.read("publication.json", {}) or {}
            status = "NOT_PUBLISHED"
            reason = "The result is committed on the local branch, but not published: " + str(
                published.get("reason") or "publish did not run")[:500]
        ok = status in ("COMMITTED", "OPEN", "UNCONFIRMED")
        if status == "REFUSED":
            codes = [c for c in state.get("result_codes") or [] if c in REFUSED_CODES]
        elif status == "UNCONFIRMED":
            codes = [c for c in checked.get("failing") or [] if isinstance(c, str)]
        else:
            codes = []
        before = self.coverage_before(state)
        lines = ["# Analysis result", "", "Status: " + status, "", reason, "",
                 "- Candidates: " + str(settled.get("candidates", 0)) + ", confirmed: " + str(checked.get("confirmed", 0)),
                 "- Open questions: " + str(settled.get("open", 0)) + " (open-questions.json)",
                 "- Coverage before: " + str(before.get("covered", "-")) + "/" + str(before.get("total", "-"))
                 + ", after: " + (str(checked["covered"]) + "/" + str(checked["total"]) if checked.get("total", -1) >= 0 else "-"),
                 "- Commit: " + (checked.get("commit") or "none")
                 + (" (PR: " + str(publication["pr_url"]) + ")" if publication.get("pr_url")
                    else " (local branch; nothing was pushed)"), ""]
        rework = state.get("result_rework")
        if rework:
            lines[-1:-1] = ["- Rework: round " + str(rework["round"] + 1) + " after the result gate refused "
                            + ", ".join(rework["codes"]) + " (result/rework/)"]
        if publication.get("ready"):
            lines[-1:-1] = ["- Ready: " + str(publication["ready"]["status"]) + ", draft: "
                            + str(publication["ready"]["draft"]).lower()]
        notes, left_out = self.search_notes(state)
        if left_out:
            lines[-1:-1] = ["- Search notes left out: " + str(left_out) + " (loops/<n>/hypotheses.json, dropped)"]
        if notes:
            lines[-1:-1] = ["- Search notes: " + str(len(notes)) + " (listed below)"]
            lines += ["## Search notes", "",
                      "What the lanes looked at and ruled out. These are not findings.", ""]
            lines += ["- " + n["lane"] + ", loop " + str(n["loop"]) + ": " + n["subject"] + ": " + n["text"]
                      for n in notes] + [""]
        lines += self.review_report_block(state)
        self.save("report.md", "\n".join(lines))
        if context:
            self.update(result={"ok": ok, "status": status})
            self.notice("result", "result", "result", status.lower(), outcome=status.lower())
        return {"ok": ok, "status": status, "reason": reason, "report": str(self.artifacts / "report.md"),
                "codes": ",".join(codes), "open": int(settled.get("open", 0)) if status == "OPEN" else 0,
                **rcf.metric_output("rcf-analyze", status, {})}


def finding_line(finding: dict[str, Any]) -> str:
    named = " (" + finding["hypothesis"] + ")" if finding["hypothesis"] else ""
    return (finding["id"] + " (round " + str(finding["round"]) + ") " + finding["file"] + ":" + str(finding["line"]) + " " + finding["kind"] + named + ": "
            + finding["text"])


def end_codes(status: str, cwd: Path | None) -> set[str]:
    """The reason codes the ended comment may name for a status: the REFUSED_CODES, or for UNCONFIRMED the ids of the
    checkout policy's analyze checks and coverage. A policy that cannot be read leaves only coverage. Only the analyze
    key is validated, as preflight does: an analyze-only project has no deliver checks."""
    if status == "REFUSED":
        return set(REFUSED_CODES)
    if status != "UNCONFIRMED":
        return set()
    try:
        if cwd is None:
            raise ValueError("No checkout")
        loaded, _ = rcf.load_policy(rcf.checkout_reader(cwd))
        analyze.validate_analyze(loaded, rcf.matches, rcf.validate_commands, rcf.safe_argv, rcf.plain_relative)
        return {c["id"] for c in loaded["analyze"]["checks"]} | {"coverage"}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {"coverage"}


def run_action(action: str, data: dict[str, Any]) -> dict[str, Any]:
    if action not in ACTIONS:
        raise ValueError("Unknown action: " + action)
    return getattr(AnalyzeGates(), action)(data)
