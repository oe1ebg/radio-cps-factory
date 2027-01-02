#!/usr/bin/env python3
"""radio-cps-factory gates. Archon owns orchestration; these checks decide every transition.

Agents propose. A stage passes only on evidence this module produced itself, bound to the approved
specification digest and the exact commit. Every check and test runs without access to serial or USB
devices unless the project policy allows it. Nothing confidential from an oracle may leave the machine, with two
exceptions, both to the bench host and only with a bench batch the owner approved: its input files, and the repository
at the run's commit when the batch uses {checkout} (docs/bench.md, "Inputs" and "Checkout").
"""
from __future__ import annotations

import base64
import contextlib
import copy
import fcntl
import functools
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import pwd
import re
import shutil
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Iterator, NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ask  # noqa: E402
import bench  # noqa: E402
import intake  # noqa: E402
import leakguard  # noqa: E402
import remote  # noqa: E402

POLICY_FILE = ".archon/radio-cps-factory.json"
# The allow-list of the ended comment on the issue (intake.end_fields): the verdict words of result, and the stop
# words of spec_result.
END_STATUSES = ("READY", "ESCALATED", "REJECTED", "STOPPED")
STATE_PREFIX = "rcf/orders/"
QA_DIR = ".factory-qa"
# The run keeps QA's test sources as evidence, not build output: these directories, symlinks and large files stay out.
QA_ARCHIVE_SKIP = {"target", "node_modules", "__pycache__", ".pytest_cache", ".venv", "build", "dist", ".gradle"}
QA_ARCHIVE_MAX_BYTES = 256 * 1024
# Read-only seed sources (run inputs seed and seed_paths): files of another registered project at one commit, in
# the run's artifacts, outside the checkout. The sandbox lets agents write only in the checkout and tool caches.
SEED_DIR = "seed"
SEED_MAX_FILES, SEED_MAX_BYTES, SEED_MAX_PATTERNS = 2000, 20 * 1024 * 1024, 200
# An order above one of these sizes needs the owner's approval; policy keys of the same name, in lower case.
APPROVE_OVER_REQUIREMENTS, APPROVE_OVER_AFFECTED_PATHS = 15, 40
# Timeouts of the gate nodes that run policy commands, as in rcf-deliver.yaml (tests/test_rcf_contracts.py ties
# them to the workflow). The commands of one node must end before Archon ends the node; the margin covers the
# gate's own work.
GATE_MARGIN_SECONDS = 300
QA_TEST_TIMEOUT_DEFAULT, QA_TEST_TIMEOUT_MAX = 300, 1800  # seconds of one QA test: without timeout_seconds, and the cap
# oracle_checkout may wait for the clone lock, then clone, then fetch.
ORACLE_CLONE_WAIT, ORACLE_CLONE_SECONDS, ORACLE_FETCH_SECONDS = 900, 600, 600
# "locate" is a node of rcf-oracle.yaml; it must outlast the three waits above plus the margin. "qa-run" runs every
# QA test, so the timeouts of one test list must add up to less than its limit.
# "ci" waits for the project's checks of the published commit for at most ci_wait_seconds.
CI_WAIT_DEFAULT, CI_POLL_SECONDS, CI_NAMES_SHOWN, CI_NAME_LENGTH = 1800, 30, 10, 40
NODE_TIMEOUT_SECONDS = {"checkpoint": 7200, "qa-prepare": 3600, "qa-run": 7200, "radio": 21600, "ci": 7200,
                        "locate": ORACLE_CLONE_WAIT + ORACLE_CLONE_SECONDS + ORACLE_FETCH_SECONDS + GATE_MARGIN_SECONDS}
MAX_ROUNDS_TOP = 8  # the highest policy values of max_rounds, max_qa_retries and max_review_rounds
MAX_QA_RETRIES_TOP = 4
MAX_REVIEW_ROUNDS_TOP = 4
SYNC_ROUNDS = 2  # rounds that merge a target that advanced after a ready round, and validate again
# Owner approvals of extra affected_paths per run (a round that changed or needs files outside the approved scope).
PATH_APPROVALS = 2
BLOCKED_QUESTIONS = 2  # questions per run to the owner about a blocked implementer that needs no path; then it stops
ANSWER_REFUSALS = 3  # owner texts per run that the gate refuses (too long, leak filter) before the run stops
# The code review of a validated round (issue #308). max_review_rounds (policy) bounds the repair rounds it starts.
REVIEW_LENSES = ("seams", "code", "tests", "errors", "docs", "ux")
REVIEW_VERIFIERS = 3
# The specification review (docs/deliver.md): the full specification, and the fixed sentence of its ask on how to answer.
SPEC_DETAIL = "00-specification.md"
RADIO_SESSION = "radio-session.md"  # the full text of the operator's radio session ask
SPEC_ASK_HOW = ("Approve, with your decisions or answers as text, to continue; reject with text for a reworked "
                "specification, or without text to stop. Approval does not authorize merging.")
REVIEW_ASKS = 2  # questions per run to the owner about findings kept at the review limit; then it stops
REVIEW_LENS_FINDINGS = 30
REVIEW_FINDING_KEYS = ("file", "line", "severity", "requirement", "text", "prior")
REVIEW_SEVERITIES = ("blocking", "note")
# A verifier's vote: two "no" to a question demote a blocking finding to that status.
REVIEW_DEMOTIONS = (("real", "disproved"), ("belongs", "pre_existing"))
REVIEW_VOTE_KEYS = ("id", *(question for question, _ in REVIEW_DEMOTIONS), "reason")
REVIEW_RESOLVED_KEYS = ("id", "reason")  # a lens's answer that closes an earlier finding
REVIEW_TEXT_MAX = 300
REVIEW_BRIEF_FINDINGS = 20  # kept findings in a brief and in the owner's question
REVIEW_PR_NOTES = 60  # review notes in a PR body, which GitHub limits to 65536 characters
# The most iterations the build loop can use; the gates enforce each part.
ROUND_ITERATIONS = (MAX_ROUNDS_TOP + MAX_QA_RETRIES_TOP + SYNC_ROUNDS + PATH_APPROVALS + BLOCKED_QUESTIONS
                    + ANSWER_REFUSALS + MAX_REVIEW_ROUNDS_TOP + REVIEW_ASKS)
OWNER_TEXT_MAX = 8000  # characters of owner text (answers, feedback, approval); longer text is refused, never cut
SPEC_REWORKS = 3  # reworked specifications per run, after gate problems or the owner's answers or feedback
# Files that change together (issue #186): the recent commits read, the largest commit that still counts (a wider one
# is a bulk change such as a rename or a formatter run; a feature commit can touch a hundred files), and the rules for
# a companion: changed together with a listed path in at least CO_CHANGE_MIN commits, and in at least CO_CHANGE_SHARE
# of the commits that changed that path.
CO_CHANGE_COMMITS = 400
CO_CHANGE_WIDEST = 300
CO_CHANGE_MIN = 3
CO_CHANGE_SHARE = 0.75
CO_CHANGE_LIMIT = 20
# Archon resumes a failed run at the provider's reset time when every failed node failed on a provider usage or rate
# limit (workflows.autoResumeOnQuotaReset, on by default). These are its node error texts for those two classes.
PROVIDER_LIMIT_ERRORS = ("the provider's usage or credit limit is used up", "provider reported rate_limited")
SHELLS = {"sh", "bash", "zsh", "fish", "dash", "ksh", "cmd", "cmd.exe", "powershell", "pwsh"}
DEVICE_PROFILE = ('(version 1)(allow default)'
                  '(deny file-read* file-write* file-ioctl (regex #"^/dev/(cu|tty)\\.") (regex #"^/dev/(usb|hid|bpf)"))')
REJECTED = "The project's commit hook rejected the commit"
HOOK_NAMES = ("pre-commit", "prepare-commit-msg", "commit-msg", "pre-merge-commit")  # hooks that can reject a commit
UNSIGNED = "Commits of this run carry no valid signature of the automation identity: "
UNCHANGED = "The candidate has no commit of its own ahead of its base"
COMMIT_TYPES = ("feat", "fix", "refactor", "test", "docs", "chore", "perf", "build", "ci")
COMMIT_MESSAGE = re.compile("(" + "|".join(COMMIT_TYPES) + r")(\([a-z0-9._/-]+\))?!?: \S.{2,98}")
LEAK_ALLOW_MAX = 50
LEAK_LITERALS_MAX = 20
# Commit trailers an implementer may fill (issue #188): the keys come from the policy, the values from the implementer.
ALWAYS_AFFECTED_MAX = 20
SPEC_FILES_MAX = 20
TRAILER_KEY = re.compile(r"[A-Z][A-Za-z0-9-]{0,39}")
TRAILERS_MAX = 10
TRAILER_VALUE_MAX = 200
# Every key a policy may have. An unknown key is refused: a misspelled key would otherwise be ignored without notice.
POLICY_KEYS = frozenset((
    "schema_version", "checks", "oracle_checks", "oracle_fixtures", "protected_paths", "safety_paths",
    "safety_requirements", "approve_safety_changes", "qa_allowed_executables", "generate", "qa_setup", "deny_list_env",
    "oracles", "oracle", "spec_file", "spec_files", "requirement_pattern", "max_rounds", "max_qa_retries",
    "max_review_rounds", "approve_over_requirements", "approve_over_affected_paths", "publication", "seed_sources", "stack",
    "target_remote", "target_branch", "allow_device_access", "radio", "radios", "min_free_gb", "max_worktrees",
    "required_tools", "leak_allow", "leak_allow_literals", "refresh_prs", "rulings_file",
    "ci_checks", "ci_wait_seconds", "always_affected",
    "commit_trailers", "bench", "analyze", "check_niceness", "check_jobs", "short_name"))


# The metrics the workflows record. Archon reads a node's `metrics` output; the cards of .shared/metric-views.json read
# them by name. name -> (kind, unit, workflows that record it). A record holds numbers only: no path, project name or
# oracle content.
METRICS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "rcf.triage_routed": ("count", "issues", ("rcf-triage",)),
    "rcf.triage_to_deliver": ("count", "issues", ("rcf-triage",)),
    "rcf.triage_to_bench": ("count", "issues", ("rcf-triage",)),
    "rcf.triage_to_analyze": ("count", "issues", ("rcf-triage",)),
    "rcf.triage_to_owner": ("count", "issues", ("rcf-triage",)),
    "rcf.oracle_checks_run": ("count", "checks", ("rcf-deliver",)),
    "rcf.oracle_checks_passed": ("count", "checks", ("rcf-deliver",)),
    "rcf.deliver_runs": ("count", "runs", ("rcf-deliver",)),
    "rcf.deliver_escalated": ("count", "runs", ("rcf-deliver",)),
    "rcf.deliver_rounds": ("score", "rounds", ("rcf-deliver",)),
    "rcf.deliver_prs_opened": ("count", "prs", ("rcf-deliver",)),
    "rcf.analyze_candidates": ("count", "findings", ("rcf-analyze",)),
    "rcf.analyze_candidates_confirmed": ("count", "findings", ("rcf-analyze",)),
    "rcf.analyze_candidates_evidence": ("count", "findings", ("rcf-analyze",)),
    "rcf.analyze_open": ("count", "questions", ("rcf-analyze",)),
    "rcf.refresh_runs": ("count", "runs", ("rcf-refresh",)),
    "rcf.refresh_prs_refreshed": ("count", "prs", ("rcf-refresh",)),
    "rcf.refresh_prs_labelled": ("count", "prs", ("rcf-refresh",)),
    "rcf.refresh_prs_deferred": ("count", "prs", ("rcf-refresh",)),
    "rcf.runs": ("count", "runs", ("rcf-triage", "rcf-deliver", "rcf-bench", "rcf-analyze")),
}

# An Archon dimension value (guides/metrics.md, metric_dimensions).
DIMENSION_VALUE = re.compile(r"[A-Za-z0-9_.:@/-]{1,64}")


def metric_records(values: dict[str, float]) -> list[dict[str, Any]]:
    """Archon's metric records for a node's output, in the order given. An unknown name raises KeyError."""
    return [{"name": name, "kind": METRICS[name][0], "unit": METRICS[name][1], "subject": None, "value": value}
            for name, value in values.items()]


def metric_output(workflow: str, status: str, values: dict[str, float]) -> dict[str, list[dict[str, Any]]]:
    """The metric output of the node that ends a run: the records of `values`, then one rcf.runs record split by the
    workflow and the run's outcome, as Archon's metric_dimensions (one entry per record; {} is none). The outcome is
    qualified by the workflow, so a split by outcome alone shows runs per workflow and outcome. A status that is no
    dimension value counts as "other": a metric never fails the end of a run."""
    outcome = workflow + "/" + str(status).lower()
    run = {"workflow": workflow, "outcome": outcome if DIMENSION_VALUE.fullmatch(outcome) else workflow + "/other"}
    return {"metrics": metric_records({**values, "rcf.runs": 1}), "metric_dimensions": [{} for _ in values] + [run]}



# ---------------------------------------------------------------- utilities

def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


PORT_PATTERN = re.compile(r"/dev/(?:(?:cu|tty)\.[A-Za-z0-9._-]+|tty(?:USB|ACM)[0-9]+|serial/by-(?:id|path)/[A-Za-z0-9._:+-]+)")


def port_key(port: str) -> str:
    """One name per physical port: symlinks resolved, macOS tty. folded onto cu."""
    return re.sub(r"^/dev/tty\.", "/dev/cu.", os.path.realpath(port))


@functools.lru_cache(maxsize=None)
def bwrap_works(bwrap: str) -> str:
    """Empty when bubblewrap can build the isolation on this machine, else the reason it cannot."""
    try:
        probe = subprocess.run([bwrap, "--bind", "/", "/", "--dev", "/dev", "--", "true"],
                               capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    return "" if probe.returncode == 0 else (probe.stderr.strip()[:300] or "exit " + str(probe.returncode))


# Variables a command the implementer wrote or influences must not see, besides those the policy names.
SECRET_ENVS = ("FACTORY_SIGNING_CONFIG", bench.JOB_KEY_ENV, "FACTORY_GH_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
               "SSH_AUTH_SOCK", "ANTHROPIC_API_KEY", "GITHUB_APP_PRIVATE_KEY", "GITHUB_APP_PRIVATE_KEY_PATH",
               "ARCHON_GITHUB_APP_REPO", "ARCHON_GIT_CREDENTIAL", "ARCHON_GIT_CREDENTIAL_PORT", "ARCHON_PORT")
# What an agent shell must not see in App mode. Archon gives every node the installation token, the run's credential
# source and its secret (the gh shim and the helper need both to get a token) and the App settings; the agents'
# settings blank them.
AGENT_BLANK_ENVS = ("GH_TOKEN", "GITHUB_TOKEN", "ARCHON_GIT_CREDENTIAL", "ARCHON_GIT_CREDENTIAL_PORT", "ARCHON_GITHUB_APP_REPO", "GITHUB_APP_PRIVATE_KEY",
                    "GITHUB_APP_PRIVATE_KEY_PATH", "ARCHON_PORT")


# Set for the project's hooks in the gate's commit: the leak filter has checked every change the implementer made
# against the deny lists. The rest of that commit is content of the target branch, merged in.
DIFF_FILTERED = "RCF_DIFF_FILTERED"


class Secrets(NamedTuple):
    """What a gate-run command must not reach: environment variables it does not get, paths it cannot read."""
    env: frozenset[str] = frozenset()
    paths: tuple[str, ...] = ()


def sbpl(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def firefox_folder() -> str:
    """The account's personal Firefox folder on macOS; Firefox ignores HOME. macOS privacy protection can block the
    content of its profiles.ini while the file stays visible, and Firefox then exits, also with -profile. With the
    folder hidden, Firefox starts as if there were no personal profile (issue #449). The sandbox matches real paths."""
    return os.path.realpath(os.path.join(pwd.getpwuid(os.getuid()).pw_dir, "Library/Application Support/Firefox"))


def isolation_prefix(allow_devices: bool, device: str | None = None, deny_read: tuple[str, ...] = ()) -> list[str]:
    """Commands run without serial/USB device access unless the policy allows it. With device, exactly that
    radio port is opened up and every other device stays denied. deny_read lists paths (a directory with
    everything below it, or a file) the command cannot read, also when devices are allowed. Network access
    stays. Fails closed.
    macOS: sandbox-exec denies the device nodes (the port under both its cu. and tty. names), the paths
    and the account's Firefox folder.
    Linux: bubblewrap mounts the host filesystem without device nodes and an empty /dev (null, zero,
    random, tty, pts, shm); the port alone is bound into it. A denied directory is an empty tmpfs, a denied file
    is /dev/null."""
    if allow_devices and not deny_read:
        return []
    system = platform.system()
    if system == "Darwin" and Path("/usr/bin/sandbox-exec").exists():
        profile = "(version 1)(allow default)" if allow_devices else DEVICE_PROFILE
        profile += "(deny file-read* (subpath " + sbpl(firefox_folder()) + "))"
        if device and not allow_devices:
            names = sorted({device, re.sub(r"^/dev/(cu|tty)\.", lambda m: "/dev/" + ("tty" if m.group(1) == "cu" else "cu") + ".", device)})
            profile += "(allow file-read* file-write* file-ioctl " + " ".join('(literal "' + n + '")' for n in names) + ")"
        for path in deny_read:
            profile += "(deny file-read* (" + ("subpath " if os.path.isdir(path) else "literal ") + sbpl(path) + "))"
        return ["/usr/bin/sandbox-exec", "-p", profile]
    if system == "Linux":
        bwrap = shutil.which("bwrap")
        if not bwrap:
            raise ValueError("Device isolation on Linux needs bubblewrap (bwrap); install it" + (
                " (it also hides the signing folder and the deny lists from checks)" if allow_devices
                else ", or set allow_device_access only if no radio can be attached"))
        reason = bwrap_works(bwrap)
        if reason:
            raise ValueError("bubblewrap cannot isolate devices here (unprivileged user namespaces "
                             "may be disabled): " + reason)
        prefix = [bwrap, "--bind", "/", "/"] + ([] if allow_devices else ["--dev", "/dev"])
        for path in deny_read:
            if os.path.isdir(path):
                prefix += ["--tmpfs", path]
            elif os.path.exists(path):
                prefix += ["--ro-bind", "/dev/null", path]
        if device and not allow_devices:
            real = os.path.realpath(device)
            for name in sorted({real, device}):
                prefix += ["--dev-bind", real, name]
        return [*prefix, "--"]
    if allow_devices:
        raise ValueError("No sandbox on this platform to hide the signing folder and the deny lists from checks "
                         "(macOS sandbox-exec or Linux bubblewrap)")
    raise ValueError("No device isolation on this platform; set allow_device_access only if no radio can be attached")


# Browsers set up their own macOS sandbox for their child processes, and that fails inside sandbox-exec: the browser
# hangs or crashes (issues #178, #180). Under the gate's sandbox, which still denies the devices and the factory's
# secrets, a command gets Firefox's documented switches that turn its inner sandbox off. Chrome has no such variable on
# macOS, only the --no-sandbox switch, so the command also gets RCF_NESTED_SANDBOX: a project test passes --no-sandbox
# to a Chromium-based browser when it is set.
NESTED_SANDBOX_ENV = {name: "1" for name in (
    "RCF_NESTED_SANDBOX",
    "MOZ_DISABLE_CONTENT_SANDBOX", "MOZ_DISABLE_GMP_SANDBOX", "MOZ_DISABLE_RDD_SANDBOX",
    "MOZ_DISABLE_SOCKET_PROCESS_SANDBOX", "MOZ_DISABLE_UTILITY_SANDBOX", "MOZ_DISABLE_GPU_SANDBOX")}


def sandbox_env(prefix: list[str]) -> dict[str, str]:
    """The variables a command needs because it runs under the given isolation prefix."""
    return dict(NESTED_SANDBOX_ENV) if prefix[:1] == ["/usr/bin/sandbox-exec"] else {}


# Gate-run commands (checks, generate and qa_setup steps, oracle and radio checks) run at a lower CPU priority, so a
# parallel build cannot starve the machine. Policy check_niceness lowers it (0 turns it off); check_jobs caps the
# parallel jobs of the usual tools. RCF_GATE_CHECK tells a project's own command that the gate runs it.
CHECK_NICENESS_DEFAULT = 10
CHECK_NICENESS_MAX = 19
CHECK_JOBS_MAX = 1024
GATE_CHECK_ENV = "RCF_GATE_CHECK"
CHECK_JOBS_ENV = "RCF_CHECK_JOBS"


def check_limits(policy: dict[str, Any]) -> dict[str, Any]:
    """The niceness and the extra environment of a gate-run command, from the policy. Refuses a bad value: the
    analyze and refresh paths do not run validate_policy."""
    validate_types({k: policy[k] for k in ("check_niceness", "check_jobs") if k in policy})
    env = {GATE_CHECK_ENV: "1"}
    jobs = policy.get("check_jobs")
    if jobs is not None:
        n = str(jobs)
        env.update({CHECK_JOBS_ENV: n, "CARGO_BUILD_JOBS": n, "RUST_TEST_THREADS": n, "MAKEFLAGS": "-j" + n,
                    "PYTEST_XDIST_AUTO_NUM_WORKERS": n})
    return {"nice": policy.get("check_niceness", CHECK_NICENESS_DEFAULT), "env": env}


def nice_prefix(niceness: int) -> list[str]:
    """The command that lowers the priority of what follows it, inside the isolation prefix; none at 0. Fails closed."""
    if not niceness:
        return []
    found = shutil.which("nice")
    if not found:
        raise ValueError("No nice command on this platform; set check_niceness to 0 in the policy")
    return [found, "-n", str(niceness)]


def child_env(secrets: Secrets) -> dict[str, str]:
    """The process environment without the variables of secrets. PATH, HOME, LANG and the rest stay: builds need them."""
    return {k: v for k, v in os.environ.items() if k not in secrets.env}


def stop_timed_out(process: subprocess.Popen[str]) -> tuple[str, str]:
    """End the process group of a command that ran out of time: SIGTERM, then SIGKILL. Returns what it wrote."""
    stdout, stderr = "", ""
    for sent, wait in ((signal.SIGTERM, 2), (signal.SIGKILL, 5)):
        try:
            os.killpg(process.pid, sent)
        except (ProcessLookupError, PermissionError):
            pass  # the group is gone, or only a zombie is left; the check still counts as timed out
        try:
            stdout, stderr = process.communicate(timeout=wait)
            break
        except subprocess.TimeoutExpired as error:
            # A detached grandchild can still hold the output. Keep what was read; the check failed anyway.
            stdout, stderr = (text.decode("utf-8", "replace") if isinstance(text, bytes) else text or ""
                              for text in (error.stdout, error.stderr))
    else:
        for pipe in (process.stdout, process.stderr):
            if pipe:
                pipe.close()
    return stdout, stderr


def write_command_log(path: Path, argv: list[str], stdout: str, stderr: str) -> None:
    """The log of one command: its argv, its output, then its error output."""
    path.write_text("$ " + " ".join(argv) + "\n" + stdout + "\n--- stderr\n" + stderr, encoding="utf-8")


def wait_for_flock(handle: Any, seconds: float, interval: float) -> bool:
    """Take an exclusive lock on an open file, trying every interval seconds for up to seconds. False when it stays taken."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(interval)


def read_identity(path: str) -> dict[str, Any]:
    """The automation identity file (FACTORY_SIGNING_CONFIG): name, email and the paths of its keys."""
    return json.loads(Path(path).expanduser().read_text(encoding="utf-8"))


# The signals Archon sends the gate (cancel, abandon, node timeout). execute() hands each one on to the handler that
# cleanup_on_signal() set, so both must take the same set.
ARCHON_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def archon_projects(text: str) -> list[dict[str, str]] | None:
    """The registered projects of `archon project list --json`, as {"key", "path"} each; None when the output is not
    that list. Archon 0.20 names the checkout `path`; older versions named it `default_cwd`. An entry without a key or a
    checkout is left out."""
    try:
        projects = json.loads(text).get("projects")
    except (ValueError, AttributeError):
        return None
    if not isinstance(projects, list):
        return None
    found = []
    for project in projects:
        if not isinstance(project, dict):
            continue
        key, path = project.get("key"), project.get("path") or project.get("default_cwd")
        if isinstance(key, str) and key and isinstance(path, str) and path:
            found.append({"key": key, "path": path})
    return found


def execute(argv: list[str], cwd: Path, timeout: int = 300, env: dict[str, str] | None = None,
            isolate: bool | None = None, device: str | None = None, hooks: bool = False,
            secrets: Secrets | None = None, stdin: str | None = None, mask: bool = True, nice: int = 0) -> dict[str, Any]:
    """Run argv (never a shell string). mask=False leaves a forge token in the output, for the one caller that reads it. stdin is text for the command's standard input; without it the command gets none. isolate=True denies device access except the one device given. nice lowers the command's CPU priority.
    secrets takes variables out of the command's environment and denies it reading its paths, also without isolate;
    the record keeps the plain argv. A git command runs no project hooks unless hooks=True: hooks are code from
    the checkout, and only the gate's commit runs them, isolated like the checks."""
    if not isinstance(argv, list) or not argv or any(not isinstance(x, str) or not x for x in argv):
        raise ValueError("Commands require non-empty argv arrays")
    secrets = secrets or Secrets()
    prefix = isolation_prefix(not isolate, device, secrets.paths) if isolate or secrets.paths else []
    run = ["git", "-c", "core.hooksPath=" + os.devnull, *argv[1:]] if argv[0] == "git" and not hooks else argv
    started = now()
    process: subprocess.Popen[str] | None = None

    def end_with_the_gate(number: int, frame: Any) -> None:
        """Archon signals the gate's process group (cancel, abandon, node timeout). The command runs in its own
        session and does not get that signal, so the gate ends the command's group, reaps it, then dies of the signal."""
        if process is not None:
            for sent, wait in ((signal.SIGTERM, 2), (signal.SIGKILL, 5)):
                try:
                    os.killpg(process.pid, sent)  # the whole group, also after the command itself has ended
                    process.wait(timeout=wait)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        prior = previous.get(number)
        if callable(prior) and prior is not signal.default_int_handler:
            prior(number, frame)  # the gate's own cleanup around this command (cleanup_on_signal)
        signal.signal(number, signal.SIG_DFL)
        os.kill(os.getpid(), number)

    # Radio commands do not come here: run_radio_command() lets a transfer finish, with the lock held, before the gate stops.
    forward = device is None and threading.current_thread() is threading.main_thread()
    previous = {number: signal.signal(number, end_with_the_gate) for number in ARCHON_SIGNALS} if forward else {}
    timed_out = False
    try:
        process = subprocess.Popen([*prefix, *nice_prefix(nice), *run], cwd=cwd, env={**child_env(secrets), **sandbox_env(prefix), **(env or {}),
                                                                "GIT_TERMINAL_PROMPT": "0"},
            stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", start_new_session=True)
        try:
            stdout, stderr = process.communicate(input=stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            stdout, stderr = stop_timed_out(process)
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    return {"argv": argv, "isolated": bool(prefix), "started_at": started,
            "exit_code": None if timed_out else process.returncode, "timed_out": timed_out,
            "stdout": mask_forge_token(stdout) if mask else stdout, "stderr": mask_forge_token(stderr)}


# The automation account's token (issue #206). When the machine variable is set, every forge action of the gate
# (gh, and git fetch, ls-remote and push against the target's remote) uses it and no other credential.
FORGE_TOKEN_ENV = "FACTORY_GH_TOKEN"
FORGE_GIT_HELPER = '!f() { test "$1" = get && printf "username=x-access-token\\npassword=%s\\n" "$RCF_FORGE_TOKEN"; }; f'
FORGE_DEFAULT_HOST = "github.com"
FORGE_MASK = "***"


def forge_token() -> str:
    """The automation account's token, or empty: then gh and git use the machine's own credential."""
    return os.environ.get(FORGE_TOKEN_ENV, "").strip()


# GitHub App mode (issue #323): the App that `archon serve` loads from ~/.archon/.env. gh gets a token taken fresh
# from Archon's credential helper before each call, git uses that helper, and no other credential is tried.
APP_ID_ENV = "GITHUB_APP_ID"
APP_KEY_ENVS = ("GITHUB_APP_PRIVATE_KEY", "GITHUB_APP_PRIVATE_KEY_PATH")
APP_SLUG_ENV = "GITHUB_APP_SLUG"
APP_REPO_ENV = "ARCHON_GITHUB_APP_REPO"
APP_URL_ENV = "ARCHON_GITHUB_APP_URL"
CREDENTIAL_PORT_ENV = "ARCHON_GIT_CREDENTIAL_PORT"
CREDENTIAL_ENV = "ARCHON_GIT_CREDENTIAL"
FORGE_CONFLICT = "Both FACTORY_GH_TOKEN and GitHub App settings (GITHUB_APP_ID) are set; keep one"
APP_PORT_HINT = ("App mode needs Archon's git credential source (ARCHON_GIT_CREDENTIAL_PORT), which only archon serve "
                 "gives the runs it executes: start the run from archon serve (a binding whose source the server "
                 "observes, or the Console). A run that a CLI process executes has none in App mode: "
                 "`archon workflow run`, a timer's `archon trigger fire` (such as the refresh-schedule timer) and the "
                 "wake watcher (`archon workflow wake --watch`). A paused or failed run that a CLI process continues "
                 "(`archon workflow answer` or `resume`) has none either: continue it "
                 "in archon serve")
# Installation tokens this process has seen, so that nothing it stores or raises holds one.
APP_TOKENS: set[str] = set()
# Outside a run, in App mode: the one-repository token a tool minted (issue #334) with the grant to mint it again;
# never in os.environ. GitHub installation tokens live an hour; a tool that runs longer takes a new one.
TOOL_APP: dict[str, Any] = {}
TOOL_TOKEN_LIFE = 50 * 60


def app_settings() -> bool:
    """GITHUB_APP_ID and one of the App's key variables are set."""
    return bool(os.environ.get(APP_ID_ENV, "").strip()) and any(os.environ.get(name, "").strip() for name in APP_KEY_ENVS)


def forge_mode() -> str:
    """How the gates act on GitHub: "token" (FACTORY_GH_TOKEN), "app" (App settings only), "none" (the machine's own
    credential), or "conflict" (both settings are set)."""
    if forge_token():
        return "conflict" if app_settings() else "token"
    return "app" if app_settings() else "none"


CONTINUE_ACTIONS = ("approve", "reject", "resume")
# approve and reject answer the run's paused wait (form: approval): `archon workflow answer --ref <ref> --choose
# <action>`, or `POST /api/attention/answer` with {ref, choose, text} (Archon 0.20). The ref names the wait's
# occurrence, so the owner reads it from `archon workflow attention <run>`; ANSWER_REF stands for it. Only reject
# takes a text.
ANSWER_ACTIONS = ("approve", "reject")
ANSWER_REF = "<ref>"
CONTINUE_TEXT_ACTIONS = ("reject",)
CONTINUE_TEXT = re.compile(r"[A-Za-z0-9 ,.'-]{1,60}")


def continue_command(action: str, run_id: str, text: str = "") -> str:
    """How the owner continues a paused or failed run with action on this machine (issue #364). With App settings
    (the conflict case too, since archon serve acts as the App) only archon serve gives the runs it executes a credential
    source, so the run must continue in the server: its Console or its API. In token mode the CLI command works.
    approve and reject answer the run's wait by its ref (ANSWER_REF, which `archon workflow attention <run>` lists);
    resume names the run. text (reject only) is a fixed placeholder from a template, never agent text: the CLI's
    --text, or the API body field `text`. Plain words only, so it can sit inside quotes and backticks."""
    if action not in CONTINUE_ACTIONS:
        raise ValueError("Not a way to continue a run: " + action)
    if text and (action not in CONTINUE_TEXT_ACTIONS or not CONTINUE_TEXT.fullmatch(text)):
        raise ValueError("Not a text to continue a run with: " + action)
    if app_settings():
        if action in ANSWER_ACTIONS:
            body = '{"ref": "' + ANSWER_REF + '", "choose": ["' + action + '"]' + (', "text": "' + text + '"' if text else "") + "}"
            route = "/api/attention/answer"
        else:
            body, route = '{"run": "' + run_id + '"}', "/api/run/resume"
        return "the Console of archon serve, or `POST " + route + "` with the JSON body `" + body + "` on that server"
    if action in ANSWER_ACTIONS:
        return ("`archon workflow answer --ref " + ANSWER_REF + " --choose " + action
                + (' --text "' + text + '"' if text else "") + "`")
    return "`archon workflow resume --run " + run_id + "`"


def abandon_command(run_id: str) -> str:
    """The CLI command that ends a run without its finish node. It makes no GitHub call, so it works in both modes."""
    return "archon workflow abandon --run " + run_id


# The settings a tool outside a run takes from ~/.archon/.env, where Archon reads them too.
TOOL_FILE_ENVS = (FORGE_TOKEN_ENV, APP_ID_ENV, *APP_KEY_ENVS, APP_SLUG_ENV, APP_REPO_ENV, APP_URL_ENV, "FACTORY_SIGNING_CONFIG")


def take_archon_env(names, what: str, home: Path | None = None) -> set[str]:
    """Set each of `names` that the environment does not set (blank counts as unset) from <home or ARCHON_HOME>/.env;
    the environment wins. Returns the names it set. A missing file is no file; one that cannot be read or decoded
    raises ValueError naming the file and `what` it sets, never a value."""
    path = (home or archon_home()) / ".env"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    except (OSError, ValueError):
        raise ValueError("Cannot read " + str(path) + ", which sets " + what) from None
    took: set[str] = set()
    for line in lines:
        name, sep, value = line.strip().removeprefix("export ").partition("=")
        name, value = name.strip(), value.strip()
        if sep and name in names and not os.environ.get(name, "").strip():
            if len(value) > 1 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            if value:
                os.environ[name] = value
                took.add(name)
    return took


def load_tool_settings() -> None:
    """For a tool outside a run: take the names of TOOL_FILE_ENVS that the environment does not set from
    <ARCHON_HOME>/.env; the environment wins. Raises ValueError, naming the file and no value, when that leaves both
    a token and App settings, and names the file only when it supplied one of them. A missing file is no file, and the
    check still runs; one that cannot be read or decoded raises ValueError the same way."""
    took = take_archon_env(TOOL_FILE_ENVS, "the forge credentials of tools outside a run")
    taken = bool(took & {FORGE_TOKEN_ENV, APP_ID_ENV, *APP_KEY_ENVS})
    if forge_mode() == "conflict":
        raise ValueError(FORGE_CONFLICT + (" (the environment and " + str(archon_home() / ".env") + " together set both)" if taken else ""))


def forge_mode_problem() -> str | None:
    return FORGE_CONFLICT if forge_mode() == "conflict" else None


def app_login() -> str | None:
    """The login the App acts as, <slug>[bot], or None when GITHUB_APP_SLUG is not set (Archon's default slug is not assumed)."""
    slug = os.environ.get(APP_SLUG_ENV, "").strip()
    return slug + "[bot]" if slug else None


def archon_helper() -> Path:
    return archon_home() / "bin" / "git-credential-archon"


def app_key_paths() -> list[str]:
    path = os.environ.get("GITHUB_APP_PRIVATE_KEY_PATH", "").strip()
    return [str(Path(path).expanduser())] if path and Path(path).expanduser().is_file() else []


def path_without_shim() -> str:
    """PATH without Archon's gh shim, which would replace the token the gate passes with its own."""
    shim = os.path.realpath(archon_home() / "bin" / "gh-shim")
    return os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if os.path.realpath(p) != shim)


def credential_source_env() -> dict[str, str]:
    """What Archon's credential helper needs from the run: the loopback source and the run's secret."""
    return {name: os.environ.get(name, "") for name in (CREDENTIAL_PORT_ENV, CREDENTIAL_ENV)}


def app_token(repo: str, cwd: Path) -> tuple[str | None, str]:
    """(token, reason): a fresh installation token for repo from Archon's credential helper, or, in a tool outside a
    run, the tool's own one-repository token. With no token the reason says why, and no other credential is tried."""
    if TOOL_APP:
        return tool_token(), ""
    helper = archon_helper()
    if not repo or not os.environ.get(CREDENTIAL_PORT_ENV) or not os.environ.get(CREDENTIAL_ENV):
        return None, APP_PORT_HINT
    if not os.access(helper, os.X_OK):
        return None, "Archon's credential helper is missing at " + str(helper)
    asked = execute([str(helper), "get"], cwd, timeout=30, env=credential_source_env(),
                    stdin="protocol=https\nhost=github.com\npath=" + repo + "\n\n", mask=False)
    token = next((line[9:] for line in asked["stdout"].splitlines() if line.startswith("password=")), "")
    if not token:
        return None, "Archon's credential helper gave no token: " + (asked["stderr"].strip()[:300] or "no answer")
    APP_TOKENS.add(token)
    return token, ""


def mask_forge_token(text: str) -> str:
    """Text the gate stores or raises never holds the token's value."""
    if not isinstance(text, str):
        return text
    for token in (forge_token(), *APP_TOKENS):
        if token:
            text = text.replace(token, FORGE_MASK)
    return text


def forge_git_prefix(host: str | None = None) -> list[str]:
    """Arguments for one git command that talks to the remote. They reset every configured credential helper,
    also the ones scoped to a host, and add one helper that answers from the command's environment. Order matters:
    a reset empties the list built so far, so the resets come first. Nothing is written to a file."""
    hosts = [FORGE_DEFAULT_HOST] + ([host] if host and host != FORGE_DEFAULT_HOST else [])
    resets = ["credential.helper="] + ["credential.https://" + name + ".helper=" for name in hosts]
    return [a for pair in [*resets, "credential.helper=" + FORGE_GIT_HELPER] for a in ("-c", pair)]


def forge_execute(argv: list[str], cwd: Path, timeout: int | None = None, host: str | None = None,
                  stdin: str | None = None) -> dict[str, Any]:
    """Run one forge action: a gh command, or a git command that talks to the remote. With FACTORY_GH_TOKEN set it
    uses that token and nothing else: gh gets GH_TOKEN (GITHUB_TOKEN and the other credentials are removed), git gets
    the credential helper above and the token only in its environment. A failure stays a failure; no other
    credential is tried. Without the variable this is a plain execute()."""
    extra: dict[str, Any] = {} if timeout is None else {"timeout": timeout}
    if stdin is not None:
        extra["stdin"] = stdin
    mode = forge_mode()
    if mode == "conflict":
        raise ValueError(FORGE_CONFLICT)
    if mode == "none":
        return execute(argv, cwd, **extra)
    cut = Secrets(frozenset(SECRET_ENVS))
    if mode == "app":
        return app_execute(argv, cwd, host, cut, extra)
    token = forge_token()
    if argv[0] == "gh":
        return execute(argv, cwd, env={"GH_TOKEN": token}, secrets=cut, **extra)
    if argv[0] == "git":
        # GIT_SSH_COMMAND=false: a remote that is not HTTPS (or a URL rewrite to SSH) fails instead of using the
        # machine's SSH key, also for the reads that run before preflight reports such a remote.
        return execute([argv[0], *forge_git_prefix(host), *argv[1:]], cwd,
                       env={"RCF_FORGE_TOKEN": token, "GIT_SSH_COMMAND": "false"}, secrets=cut, **extra)
    raise ValueError("Not a forge command: " + argv[0])


def app_execute(argv: list[str], cwd: Path, host: str | None, cut: Secrets, extra: dict[str, Any]) -> dict[str, Any]:
    """forge_execute in App mode. gh gets a token taken fresh from Archon's helper; git gets the helper itself and
    the run's credential source and secret, which gh never sees. A missing token is a failed result, and gh does not run."""
    if argv[0] == "gh":
        token, reason = app_token(os.environ.get(APP_REPO_ENV, ""), cwd)
        if token is None:
            return {"argv": argv, "isolated": False, "started_at": now(), "exit_code": 1, "timed_out": False,
                    "stdout": "", "stderr": reason}
        return execute(argv, cwd, env={"GH_TOKEN": token, "PATH": path_without_shim()}, secrets=cut, **extra)
    if argv[0] == "git" and TOOL_APP:
        return execute([argv[0], *forge_git_prefix(host), *argv[1:]], cwd,
                       env={"RCF_FORGE_TOKEN": tool_token(), "GIT_SSH_COMMAND": "false"}, secrets=cut, **extra)
    if argv[0] == "git":
        return execute([argv[0], *app_git_prefix(host), *argv[1:]], cwd,
                       env={"GIT_SSH_COMMAND": "false", **credential_source_env()}, secrets=cut, **extra)
    raise ValueError("Not a forge command: " + argv[0])


def app_git_prefix(host: str | None = None) -> list[str]:
    """The resets of forge_git_prefix, then Archon's credential helper, which answers by repository path."""
    resets = forge_git_prefix(host)[:-2]
    settings = ["credential.helper=!" + shlex.quote(str(archon_helper())), "credential.https://github.com.useHttpPath=true"]
    return [*resets, *[a for pair in settings for a in ("-c", pair)]]


def forge_remote_problem(cwd: Path, remote: str) -> tuple[str | None, str | None]:
    """(host, problem) of the remote under the credential rule. With a token or App mode only an HTTPS remote is
    allowed: the gate never pushes with another credential, and an SSH remote would use the machine's key. Archon's
    helper answers only for github.com."""
    mode = forge_mode()
    if mode not in ("token", "app"):
        return None, None
    got = execute(["git", "remote", "get-url", remote], cwd)
    url = got["stdout"].strip()
    if got["exit_code"] != 0:
        return None, None  # no such remote: nothing to push to
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        return None, (("FACTORY_GH_TOKEN is set" if mode == "token" else "GitHub App mode is on") + ", but the remote "
                      + remote + " is not an HTTPS URL; the gate pushes only with "
                      + ("the automation account's token" if mode == "token" else "Archon's installation token"))
    if mode == "app" and parts.hostname != FORGE_DEFAULT_HOST:
        return None, "In App mode the remote must be on github.com; Archon's credential helper answers only there"
    return parts.hostname, None


def git(cwd: Path, *args: str) -> str:
    result = execute(["git", *args], cwd)
    if result["exit_code"] != 0:
        raise ValueError("git " + args[0] + " failed: " + result["stderr"].strip()[:500])
    return result["stdout"].strip()


def valid_pattern(pattern: Any) -> bool:
    if not isinstance(pattern, str) or not pattern or len(pattern) > 200:
        return False
    try:
        re.compile(pattern)
    except re.error:
        return False
    return True


def trailer_rules(policy: dict[str, Any]) -> dict[str, str | None]:
    """Policy commit_trailers as key -> pattern; a bare key allows any one-line value (issues #187, #188)."""
    return {x: None for x in policy.get("commit_trailers") or [] if isinstance(x, str)} | {
        x["key"]: x["pattern"] for x in policy.get("commit_trailers") or [] if isinstance(x, dict)}


def changed(cwd: Path) -> list[str]:
    """Tracked changes against HEAD plus untracked files, as repository-relative paths. A move lists both paths."""
    out = execute(["git", "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames"], cwd)["stdout"]
    return sorted({entry[3:] for entry in out.split("\0") if len(entry) > 3})


def spec_paths(cwd: Path, policy: dict[str, Any]) -> list[str]:
    """The repository files that hold the project's requirement IDs, sorted. The one owner of this list: preflight, init
    and the specification agent take it from here. Without spec_files: spec_file (default SPEC.md) if it is a file.
    With it: the tracked files its globs match. Preflight refuses untracked files, so these are the files on disk."""
    if "spec_files" not in policy:
        name = policy.get("spec_file", "SPEC.md")
        return [name] if (cwd / name).is_file() else []
    found = sorted(p for p in git(cwd, "ls-files", "-z").split("\0") if p and matches(p, policy["spec_files"]))
    root = cwd.resolve()
    for name in found:
        path = (cwd / name).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("spec_files matches " + name + ", which is not a file inside the repository")
    if not found:
        raise ValueError("spec_files matches no tracked file")
    return found


def spec_index(cwd: Path, files: list[str], policy: dict[str, Any], rev: str | None = None) -> dict[str, list[str]]:
    """The requirement IDs of each spec file (spec_paths), sorted: the one place that scans spec files for IDs. Init
    records the base tree's index in the run context, and spec_ids is its union. Without rev it reads the working
    tree; with rev, the files at that commit, leaving out a file the commit does not have."""
    pattern = r"\b(" + policy.get("requirement_pattern", r"R\d+[a-z]?") + r")\b"
    index = {}
    for name in files:
        if rev is None:
            text = (cwd / name).read_text(encoding="utf-8")
        else:
            shown = execute(["git", "show", rev + ":" + name], cwd)
            if shown["exit_code"] != 0:
                continue
            text = shown["stdout"]
        index[name] = sorted(set(re.findall(pattern, text)))
    return index


OPENSPEC_CHANGES = "openspec/changes/"
OPENSPEC_CHECK = "@openspec"  # the checkpoint's entry for the OpenSpec rules; "@" is never a policy check ID
CHANGE_SLUG = r"[a-z0-9]+(?:-[a-z0-9]+)*"
CHANGE_NAME_MAX = 64


def openspec_changes(cwd: Path, issue: int | None) -> dict[str, Any]:
    """The OpenSpec facts of the run's base tree. The one owner: init records them in the run context, and the
    specification gate and the agents read them there. present: openspec/ has tracked files. config:
    "openspec/config.yaml" when it is tracked, else "". active: the directories directly under openspec/changes/ in
    HEAD's tree, without archive, sorted; a symlink or a file there is not a change. mine: the active changes of the
    run's issue (named "<issue>-<slug>"), [] without an issue. issue: the run's issue number or None."""
    tracked = [p for p in git(cwd, "ls-files", "-z", "--", "openspec/").split("\0") if p]
    if not tracked:
        return {"present": False, "config": "", "active": [], "mine": [], "issue": issue}
    active = active_changes(cwd, "HEAD")
    mine = [n for n in active if re.fullmatch(str(issue) + "-" + CHANGE_SLUG, n)] if issue is not None else []
    return {"present": True, "config": "openspec/config.yaml" if "openspec/config.yaml" in tracked else "",
            "active": active, "mine": mine, "issue": issue}


def tree_dirs(cwd: Path, rev: str, folder: str) -> list[str]:
    """The names of the directories directly under folder (with a trailing /) in rev's tree, sorted. A symlink or a
    file there is not a directory."""
    entries = [e for e in git(cwd, "ls-tree", "-z", rev, folder).split("\0") if e]
    return sorted(name.rsplit("/", 1)[-1] for meta, name in (e.split("\t", 1) for e in entries) if meta.split()[1] == "tree")


def active_changes(cwd: Path, rev: str) -> list[str]:
    """The active OpenSpec changes in rev's tree: the directories directly under openspec/changes/, without archive.
    The one owner: init's facts (openspec_changes) and the checkpoint's OpenSpec rules read it."""
    return [n for n in tree_dirs(cwd, rev, OPENSPEC_CHANGES) if n != "archive"]


def openspec_line(record: dict[str, Any]) -> str:
    """The PR body's line from the checkpoint's OpenSpec record (Gates.openspec_problems): the archived changes or that
    there is none, the requirement IDs added and modified, and the changed spec files that no requirement declares. Only
    a run that changed no spec file and archived no change has no new behaviour."""
    if not any(record.values()):
        return "**OpenSpec:** no OpenSpec change (no new behaviour)"
    return "**OpenSpec:** " + "; ".join(
        ["archived " + ", ".join(OPENSPEC_CHANGES + "archive/" + name + "/" for name in record["archived"])
         if record["archived"] else "no archived change"]
        + [label + " " + ", ".join(record[key]) for key, label in (
            ("added", "added"), ("modified", "modified"),
            ("undeclared", "changed spec files that no requirement declares:")) if record[key]])


# Path globs, as in gitignore: `*` and `?` stay within one path segment, `[...]` is one character of a segment,
# `**` as a whole segment matches any number of segments (`dir/**` is the whole tree below dir, `**/x` is x at
# any depth, `a/**/b` is b anywhere below a, a/b included).
GLOB_ANY, GLOB_SEGMENT = "any", "segment"  # character labels: any character, or any character but /


def glob_tokens(glob: str) -> list[tuple[str, Any]]:
    """('lit', c), ('one', None) for ? and [...], ('star', None), ('deep', None) for **/ and ('tree', None) for /**."""
    tokens: list[tuple[str, Any]] = []
    i = 0
    while i < len(glob):
        if glob.startswith("**", i) and (i == 0 or glob[i - 1] == "/"):
            if glob.startswith("**/", i):
                tokens.append(("deep", None))
                i += 3
                continue
            if i + 2 == len(glob):
                tokens.append(("tree", None))
                i += 2
                continue
        c = glob[i]
        if c == "*":
            tokens.append(("star", None))
            while i + 1 < len(glob) and glob[i + 1] == "*":
                i += 1
        elif c == "?":
            tokens.append(("one", None))
        elif c == "[" and "]" in glob[i + 2:]:
            close = glob.index("]", i + 2)
            body = glob[i + 1:close]
            tokens.append(("one", ("^" + body[1:]) if body.startswith("!") else body))
            i = close
        else:
            tokens.append(("lit", c))
        i += 1
    return tokens


def glob_regex(glob: str) -> re.Pattern[str]:
    parts = []
    for kind, value in glob_tokens(glob):
        if kind == "lit":
            parts.append(re.escape(value))
        elif kind == "one":
            parts.append("[^/]" if value is None else "(?!/)[" + value.replace("\\", "\\\\") + "]")
        elif kind == "star":
            parts.append("[^/]*")
        elif kind == "deep":
            parts.append("(?:.*/)?")
        else:
            parts.append(".*")
    return re.compile("".join(parts), re.S)


def plain_relative(path: Any) -> bool:
    """A relative path or glob in the one form the matchers compare: / separators, no empty, . or .. segment."""
    return (isinstance(path, str) and not path.startswith("/") and "\\" not in path and "\0" not in path
            and all(part not in ("", ".", "..") for part in path.split("/")))


def matches(name: str, patterns: list[str]) -> bool:
    """A path against globs, segment-aware (see glob_tokens)."""
    return any(glob_regex(p).fullmatch(name) for p in patterns)


def glob_automaton(glob: str) -> tuple[list[list[tuple[Any, int]]], list[list[int]], int]:
    """A small NFA: per state its labelled moves (label: a character, GLOB_SEGMENT or GLOB_ANY) and epsilon moves.
    A character class counts as GLOB_SEGMENT, which can only widen the result towards "overlap"."""
    moves: list[list[tuple[Any, int]]] = [[]]
    eps: list[list[int]] = [[]]

    def new() -> int:
        moves.append([])
        eps.append([])
        return len(moves) - 1

    state = 0
    for kind, value in glob_tokens(glob):
        nxt = new()
        if kind == "lit":
            moves[state].append((value, nxt))
        elif kind == "one":
            moves[state].append((GLOB_SEGMENT, nxt))
        elif kind == "star":
            moves[state].append((GLOB_SEGMENT, state))
            eps[state].append(nxt)
        elif kind == "tree":
            moves[state].append((GLOB_ANY, state))
            eps[state].append(nxt)
        else:  # deep: (.*/)?
            inner = new()
            eps[state].append(nxt)
            moves[state].append((GLOB_ANY, inner))
            moves[inner].append((GLOB_ANY, inner))
            moves[inner].append(("/", nxt))
            moves[state].append(("/", nxt))
        state = nxt
    return moves, eps, state


def labels_meet(a: Any, b: Any) -> bool:
    if a == GLOB_ANY or b == GLOB_ANY:
        return True
    if a == GLOB_SEGMENT and b == GLOB_SEGMENT:
        return True
    if a == GLOB_SEGMENT:
        return b != "/"
    if b == GLOB_SEGMENT:
        return a != "/"
    return a == b


def overlaps(first: str, second: str) -> bool:
    """Whether some path matches both globs: a search over the product of their automata. Exact, except that
    a character class counts as any character of a segment, so an undecided case reports an overlap."""
    (m1, e1, end1), (m2, e2, end2) = glob_automaton(first), glob_automaton(second)

    def closure(states: set[tuple[int, int]]) -> set[tuple[int, int]]:
        todo, seen = list(states), set(states)
        while todo:
            a, b = todo.pop()
            for pair in [(n, b) for n in e1[a]] + [(a, n) for n in e2[b]]:
                if pair not in seen:
                    seen.add(pair)
                    todo.append(pair)
        return seen

    seen = closure({(0, 0)})
    todo = list(seen)
    while todo:
        a, b = todo.pop()
        if (a, b) == (end1, end2):
            return True
        for la, na in m1[a]:
            for lb, nb in m2[b]:
                if labels_meet(la, lb):
                    for pair in closure({(na, nb)}):
                        if pair not in seen:
                            seen.add(pair)
                            todo.append(pair)
    return False


def overlapping(globs: list[str], patterns: list[str]) -> list[str]:
    """Each overlapping pair as 'glob overlaps pattern'."""
    return [g + (" overlaps " + p if g != p else "") for g in globs for p in patterns if overlaps(g, p)]


def tail(text: str, limit: int = 4000) -> str:
    return text if len(text) <= limit else "…" + text[-limit:]


def rounds_outside_max_rounds(state: dict[str, Any]) -> int:
    """The rounds that other limits bound: QA retries, sync rounds, owner approvals and review repairs."""
    return sum(state.get(key, 0) for key in ("qa_retries", "sync_rounds", "path_rounds", "review_rounds"))


def own_change_tree(cwd: Path, target: str, since: str, parent_head: str | None = None) -> str:
    """The tree to diff HEAD against so that only the run's own work after `since` shows: `since` merged with what
    HEAD already has of the target, without a checkout. A diff from `since` itself would also show the target's changes
    that rounds merged. parent_head is the head of a stack parent that was merged, possibly by squash or rebase. Until
    HEAD merges the target after that, what HEAD has from upstream is the parent's commits. The first time it does,
    `since` still holds the parent's original commits, which the target does not have: they are the merge base."""
    def before_landing(commit: str) -> bool:
        has = git(cwd, "merge-base", target, commit)
        return execute(["git", "merge-base", "--is-ancestor", has, parent_head], cwd)["exit_code"] == 0

    upstream, base = git(cwd, "merge-base", target, "HEAD"), []
    if parent_head and before_landing("HEAD"):
        upstream = git(cwd, "merge-base", "HEAD", parent_head)
    elif parent_head and before_landing(since):
        base = ["--merge-base=" + git(cwd, "merge-base", since, parent_head)]
    merged = execute(["git", "--attr-source=" + target, "merge-tree", "--write-tree", "--no-messages", *base,
                      upstream, since], cwd)
    tree = (merged["stdout"].splitlines() or [""])[0]
    if merged["exit_code"] not in (0, 1) or not re.fullmatch(r"[0-9a-f]{40,64}", tree):
        raise ValueError("The change since " + since[:12] + " cannot be computed: git merge-tree --write-tree failed "
                         "(it needs git 2.40 or newer)")
    return tree


def diff_ranges(cwd: Path, tree: str, commit: str) -> tuple[str, dict[str, list[list[int]]]]:
    """The patch from tree to commit and, for each file that has lines at the commit, the [first, last] line numbers
    of its hunks there, context lines included. A binary file, a deletion and a path that git quotes have none."""
    diff = execute(["git", "-c", "core.quotepath=false", "diff", "--no-color", "--no-ext-diff", "--no-textconv",
                    "--no-renames", "--src-prefix=a/", "--dst-prefix=b/", "-U3", tree, commit], cwd)
    if diff["exit_code"] != 0:
        raise ValueError("git diff failed: " + diff["stderr"].strip()[:500])
    ranges: dict[str, list[list[int]]] = {}
    path, header = None, False
    for line in diff["stdout"].split("\n"):
        if line.startswith("diff --git "):
            path, header = None, True
        elif header and line.startswith("+++ b/"):
            path = line[len("+++ b/"):].removesuffix("\t")
        elif line.startswith("@@ "):
            header = False
            hunk = re.match(r"@@ -\S+ \+(\d+)(?:,(\d+))? @@", line)
            first, length = int(hunk[1]), int(hunk[2] or 1)
            if path and length:
                ranges.setdefault(path, []).append([first, first + length - 1])
    return diff["stdout"], ranges


def review_finding(item: Any, full: dict[str, list[list[int]]], new: dict[str, list[list[int]]],
                   requirements: set[str], prior: set[str]) -> tuple[dict[str, Any], list[str]]:
    """A lens's finding as the gate takes it, and the reason codes why it refuses it (empty: it takes it). Only the
    shape, the location and an empty text refuse a finding: another slip must not drop a blocking one. So a line break
    or an excess in the text is removed, and an unknown requirement or earlier finding is blanked. A finding that
    raises an open one again may lie anywhere in the diff (full), another only in what is new. A blocking finding in a
    file of that diff whose line is outside its hunks is taken with in_diff false: the verifiers judge it."""
    if (not isinstance(item, dict) or set(item) != set(REVIEW_FINDING_KEYS) or item["severity"] not in REVIEW_SEVERITIES
            or not all(isinstance(item[k], str) for k in ("file", "requirement", "text", "prior"))):
        return {}, ["shape"]
    taken = {**item, "text": " ".join(item["text"].split())[:REVIEW_TEXT_MAX],
             "requirement": item["requirement"] if item["requirement"] in requirements else "",
             "prior": item["prior"] if item["prior"] in prior else ""}
    line, anchors = item["line"], full if taken["prior"] else new
    taken["in_diff"] = type(line) is int and any(first <= line <= last for first, last in anchors.get(item["file"], []))
    codes = []
    if not taken["in_diff"] and not (taken["severity"] == "blocking" and type(line) is int and item["file"] in anchors):
        codes.append("anchor")
    if not taken["text"]:
        codes.append("text")
    return taken, codes


def apply_review_votes(findings: list[dict[str, Any]], voters: list[Any]) -> list[dict[str, Any]]:
    """Each finding with its status. A blocking finding stays kept unless at least two verifiers disprove it, or say
    that it was there before the change. A verifier's first vote per finding counts; a missing vote upholds."""
    votes: list[dict[str, Any]] = []
    for report in voters:
        listed = report.get("votes") if isinstance(report, dict) else None
        first: dict[str, Any] = {}
        for vote in listed if isinstance(listed, list) else []:
            if isinstance(vote, dict):
                first.setdefault(str(vote.get("id")), vote)
        votes.append(first)

    def status(finding: dict[str, Any]) -> str:
        if finding["severity"] != "blocking":
            return "note"
        cast = [v[finding["id"]] for v in votes if finding["id"] in v]
        for key, outcome in REVIEW_DEMOTIONS:
            if sum(v.get(key) is False for v in cast) >= 2:
                return outcome
        return "kept"
    return [{**f, "status": status(f)} for f in findings]


def kept_findings(record: dict[str, Any]) -> list[dict[str, Any]]:
    """The blocking findings that are open after a review: its findings.json."""
    return [*record["carried"], *(f for f in record["findings"] if f.get("status") == "kept")]


def review_line(finding: dict[str, Any]) -> str:
    """The line number is that of the commit the finding was made at: a later round may have moved the line."""
    return (finding["id"] + " " + finding["file"] + ":" + str(finding["line"])
            + ("" if finding["in_diff"] else " (line not in the diff)") + " at " + finding["commit"][:12]
            + " [" + finding["lens"] + "] "
            + finding["text"] + (" (" + finding["requirement"] + ")" if finding["requirement"] else ""))


def qa_archive_skip(directory: str, names: list[str]) -> set[str]:
    """copytree ignore function: keep QA's sources, leave build output, symlinks and large files behind."""
    skipped = set()
    for name in names:
        path = Path(directory) / name
        if name in QA_ARCHIVE_SKIP or path.is_symlink() or path.is_file() and path.stat().st_size > QA_ARCHIVE_MAX_BYTES:
            skipped.add(name)
    return skipped


# A line that reports a passing test, also when the test's name contains "error" or "failed":
# "test a_failed_command_is_an_error ... ok", "PASSED", "✓ name". Such a line is no failure.
PASSING_LINE = re.compile(r"\.\.\. ok\s*$|\bPASS(ED)?\b|^\s*[✓✔]", re.I)


def digest_lines(output: str, limit: int = 60) -> list[str]:
    """Lines that name an error, with one line of context: what a repair agent needs first. Lines of passing tests
    do not count. When there are more than limit lines, the digest keeps the first quarter (often the first error)
    and the end (where test runners summarise their failures)."""
    lines = output.splitlines()
    marker = re.compile(r"error|fail|panic|assert|expected|traceback|exception|✗|×", re.I)
    keep: set[int] = set()
    for i, line in enumerate(lines):
        if marker.search(line) and not PASSING_LINE.search(line):
            keep.update(range(max(0, i - 1), min(len(lines), i + 2)))
    return ends([lines[i][:300] for i in sorted(keep) if lines[i].strip()], limit)


def ends(items: list[Any], limit: int) -> list[Any]:
    """At most limit items: the first quarter and the rest from the end."""
    if len(items) <= limit:
        return items
    head = limit // 4
    return items[:head] + items[len(items) - (limit - head):]


ARCHON_LINE = "0.21"  # the Archon release line this pack runs on (archon-plugin.json: >=0.21.0 <0.22.0)
ARCHON_REQUIRED = "Archon " + ARCHON_LINE + ".x is required"


def archon_supported(version_text: str) -> bool:
    """Archon 0.21.x; the CLI prints for example "Archon CLI v0.21.0"."""
    return re.search(r"(?<![\d.])" + re.escape(ARCHON_LINE) + r"\.\d+(?![\d])", version_text) is not None


class CommitRejected(ValueError):
    """A project commit hook rejected the automation commit. An expected event, like a failed check."""
    def __init__(self, output: str):
        super().__init__("A project commit hook rejected the automation commit")
        self.output = output


# ---------------------------------------------------------------- policy

def validate_policy(policy: Any) -> dict[str, Any]:
    if not isinstance(policy, dict) or policy.get("schema_version") != 1:
        raise ValueError(POLICY_FILE + " must be an object with schema_version 1")
    unknown = sorted(set(policy) - POLICY_KEYS)
    if unknown:
        raise ValueError("Unknown policy " + ("key: " if len(unknown) == 1 else "keys: ") + ", ".join(unknown[:10])
                         + ". Check the spelling against the policy table in docs/architecture.md")
    try:
        validate_types(policy)
        validate_commands(policy.get("checks"), "checks", required=True)
        validate_commands(policy.get("oracle_checks", []), "oracle_checks")
        validate_commands(policy.get("qa_setup", []), "qa_setup")
        validate_generate(policy.get("generate", []))
        validate_rest(policy)
        if "bench" in policy:
            bench.validate_bench(policy["bench"])  # docs/bench.md
        if "analyze" in policy:
            import analyze  # docs/analyze.md; loaded only for a policy with that key
            analyze.validate_analyze(policy, matches, validate_commands, safe_argv, plain_relative)
        validate_node_timeouts(policy)
    except (TypeError, KeyError, AttributeError) as exc:
        # A value of a shape no rule above names. Refuse it as a policy problem; never let it end preflight unreported.
        raise ValueError("Policy has a value of the wrong type (" + type(exc).__name__ + ")")
    return policy


# ---------------------------------------------------------------- policy sources

DESCRIPTOR_FILE = ".archon/factory.json"
RCF_PROFILES = ("oracle", "product")
SF_PROFILES = ("site", "service", "pack")
# The Software Factory settings that are values; its policy documents come only from the profile. merge_queue is no
# setting of the Software Factory: it says whether tools/factory_bindings.py binds the merge queue step (rcf-land-queue).
# Nor is short_name: it names the project in item titles (docs/profiles.md, "Item titles").
SF_DESCRIPTOR_KEYS = frozenset(("validate_command", "in_work_label", "member_issues", "land_gate", "shadows",
                                "drain", "drain_size", "merge_queue", "short_name"))
SHORT_NAME = re.compile(r"[a-z0-9]{1,24}")
SHORT_NAME_RULE = "short_name must be 1 to 24 lower-case letters and digits"
LAND_GATES = ("shadow", "policy")
URL_VALUE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://|^git@|^[\w.-]+@[\w.-]+:")
OUTSIDE_PATH = re.compile(r"^(?:[/~]|\\\\|[A-Za-z]:[\\/])")
REPOSITORY_VALUE = re.compile(r"\.git(?:@|$)|^[\w.-]+/[\w.-]+@[\w./-]+$|^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+/")


POLICY_REFUSED_CODES = ("policy_missing", "policy_two_sources", "descriptor_invalid", "profile_unknown", "descriptor_leak",
                        "descriptor_unscannable")


class PolicyRefused(ValueError):
    """The project policy cannot be read. `code` is one of POLICY_REFUSED_CODES; the message never holds a
    descriptor value."""
    def __init__(self, code: str, message: str, reasons: list[str] | None = None):
        super().__init__(message)
        self.code, self.reasons = code, reasons or []


def checkout_reader(cwd: Path) -> Callable[[str], str | None]:
    """Reads a file of the checkout; None when it is absent."""
    def read(name: str) -> str | None:
        try:
            return (cwd / name).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
    return read


def commit_reader(cwd: Path, commit: str) -> Callable[[str], str | None]:
    """Reads a file as it is at a commit; None when the commit has no such file."""
    def read(name: str) -> str | None:
        if execute(["git", "cat-file", "-e", commit + ":" + name], cwd)["exit_code"] != 0:
            return None
        shown = execute(["git", "show", commit + ":" + name], cwd)
        if shown["exit_code"] != 0:
            raise ValueError("Cannot read " + name + " at " + commit[:12])
        return shown["stdout"]
    return read


def value_problem(value: str) -> str | None:
    """Why a descriptor string may not name something outside the project, or None."""
    if URL_VALUE.search(value):
        return "a URL"
    if OUTSIDE_PATH.search(value) or ".." in re.split(r"[\\/]", value):
        return "a path outside the project"
    if REPOSITORY_VALUE.search(value):
        return "a repository reference"
    return None


def descriptor_value_problems(descriptor: dict[str, Any]) -> list[str]:
    """One line per string of the descriptor (keys included) that is a URL, a path outside the project or a
    repository reference. A line names the key path and the rule, never the value."""
    found = []
    for path, text in leakguard.strings(descriptor):
        problem = value_problem(text)
        if problem is None and path.startswith("/seed_sources/") and "/" in text:
            problem = "a repository reference"
        if problem:
            found.append(path.replace("#key", " (key)").strip("/").replace("/", ".") + " is " + problem)
    return found


def profile_dir(kind: str) -> Path:
    return pack_root() / "profiles" / kind


def read_profile(kind: str) -> dict[str, Any]:
    """The rcf defaults of a kind, from the pack this run froze."""
    try:
        profile = json.loads((profile_dir(kind) / "rcf.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise PolicyRefused("profile_unknown", "The pack has no readable rcf profile " + kind) from None
    if not isinstance(profile, dict):
        raise PolicyRefused("profile_unknown", "The rcf profile " + kind + " is not an object")
    return profile


def read_sf_profile(kind: str) -> tuple[dict[str, Any], list[str]]:
    """The Software Factory settings of a kind, and the texts of its policy documents."""
    folder = profile_dir(kind) / "factory"
    try:
        settings = json.loads((folder / "settings.json").read_text(encoding="utf-8"))
        texts = [p.read_text(encoding="utf-8") for p in sorted((folder / "policy").glob("*.md"))]
    except (OSError, ValueError):
        raise PolicyRefused("profile_unknown", "The pack has no readable Software Factory profile " + kind) from None
    if not isinstance(settings, dict):
        raise PolicyRefused("profile_unknown", "The Software Factory profile " + kind + " is not an object")
    return settings, texts


def scan_names(*policies: dict[str, Any]) -> list[str]:
    """The deny-list variables the policies name, read without validating their shape."""
    names: set[str] = set()
    for policy in policies:
        oracle_list = policy.get("oracles")
        entries = [policy, *(e for e in (oracle_list if isinstance(oracle_list, list) else []) if isinstance(e, dict))]
        for entry in entries:
            listed = entry.get("deny_list_env")
            if isinstance(listed, list):
                names |= {n for n in listed if isinstance(n, str)}
    return sorted(names)


def descriptor_leaks(descriptor: dict[str, Any], profile: dict[str, Any], extra_texts: list[str] = ()) -> None:
    """Runs the outbound leak filter over the descriptor and the profile; a finding refuses with reason codes only."""
    try:
        terms = leakguard.deny_terms(scan_names(descriptor, profile))
    except ValueError as exc:
        raise PolicyRefused("descriptor_unscannable", str(exc)) from None
    merged = {**profile, **descriptor}
    allow, literals = merged.get("leak_allow"), merged.get("leak_allow_literals")
    allow = [a for a in allow if isinstance(a, str)] if isinstance(allow, list) else []
    literals = [a for a in literals if isinstance(a, str)] if isinstance(literals, list) else []
    for source, value in (("descriptor", descriptor), ("profile", profile)):
        codes: set[str] = set()
        texts = [text for _, text in leakguard.strings(value)] + (list(extra_texts) if source == "profile" else [])
        for text in texts:
            codes.update(leakguard.scan_text(text, terms, leakguard.OUTBOUND_CODES, allow, literals))
        if codes:
            raise PolicyRefused("descriptor_leak", "The " + source + " has leak findings: " + ", ".join(sorted(codes)),
                                sorted(codes))


def short_name_valid(value: Any) -> bool:
    return isinstance(value, str) and bool(SHORT_NAME.fullmatch(value))


def read_descriptor(text: str, family: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The descriptor and its profile (family "rcf": the policy defaults; "sf": the Software Factory settings).
    The leak filter runs first, so no message names a string it has not passed. It does not validate the merged
    policy."""
    try:
        descriptor = json.loads(text)
    except ValueError:
        raise PolicyRefused("descriptor_invalid", DESCRIPTOR_FILE + " is not valid JSON") from None
    if not isinstance(descriptor, dict) or descriptor.get("schema_version") != 1:
        raise PolicyRefused("descriptor_invalid", DESCRIPTOR_FILE + " must be an object with schema_version 1")
    kind = descriptor.get("profile")
    own, other = (RCF_PROFILES, SF_PROFILES) if family == "rcf" else (SF_PROFILES, RCF_PROFILES)
    if kind not in own:
        if kind in other:
            where = "the Software Factory, not on rcf workflows" if family == "rcf" else "rcf workflows, not on the Software Factory"
            raise PolicyRefused("profile_unknown", "Profile " + kind + " runs on " + where)
        raise PolicyRefused("profile_unknown", DESCRIPTOR_FILE + " names no known profile")
    if family == "rcf":
        profile, extra = read_profile(kind), []
        allowed = POLICY_KEYS
    else:
        profile, extra = read_sf_profile(kind)
        allowed = SF_DESCRIPTOR_KEYS | {"schema_version"}
    if "oracles" in descriptor and not isinstance(descriptor["oracles"], list):
        raise PolicyRefused("descriptor_invalid", "oracles must be a list")
    descriptor_leaks(descriptor, profile, extra)
    body = {k: v for k, v in descriptor.items() if k != "profile"}
    unknown = sorted(set(body) - allowed)
    if unknown:
        raise PolicyRefused("descriptor_invalid", "Unknown descriptor " + ("key: " if len(unknown) == 1 else "keys: ")
                            + ", ".join(unknown[:10]))
    problems = descriptor_value_problems(descriptor)
    if family == "sf" and descriptor.get("land_gate", "shadow") not in LAND_GATES:
        problems.append("land_gate must be shadow or policy")
    if family == "sf" and not isinstance(descriptor.get("merge_queue", False), bool):
        problems.append("merge_queue must be true or false")
    if family == "sf" and "short_name" in descriptor and not short_name_valid(descriptor["short_name"]):
        problems.append(SHORT_NAME_RULE)
    if problems:
        raise PolicyRefused("descriptor_invalid", "; ".join(problems[:10]))
    return descriptor, profile


def load_policy(read: Callable[[str], str | None]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The project's policy and where it came from, through `read` (checkout_reader or commit_reader). One of the two
    files: the old policy file, or the descriptor, which merges over its profile (the descriptor wins, key by key).
    Both, or neither, is refused. It does not call validate_policy; each caller validates what it uses."""
    old, new = read(POLICY_FILE), read(DESCRIPTOR_FILE)
    if old is not None and new is not None:
        raise PolicyRefused("policy_two_sources", "Both " + DESCRIPTOR_FILE + " and " + POLICY_FILE + " exist; keep one")
    if old is None and new is None:
        raise PolicyRefused("policy_missing", "Neither " + DESCRIPTOR_FILE + " nor " + POLICY_FILE + " exists")
    if new is None:
        try:
            policy = json.loads(old)
        except ValueError:
            raise PolicyRefused("descriptor_invalid", POLICY_FILE + " is not valid JSON") from None
        if not isinstance(policy, dict):
            raise PolicyRefused("descriptor_invalid", POLICY_FILE + " is not a JSON object")
        return policy, {"file": POLICY_FILE, "policy_digest": sha(policy)}
    descriptor, profile = read_descriptor(new, "rcf")
    merged = {**profile, **{k: v for k, v in descriptor.items() if k != "profile"}}
    protected = merged.get("protected_paths", [])
    if isinstance(protected, list) and not matches(DESCRIPTOR_FILE, [p for p in protected if isinstance(p, str)]):
        merged["protected_paths"] = [*protected, DESCRIPTOR_FILE]
    return merged, {"file": DESCRIPTOR_FILE, "profile": descriptor["profile"], "descriptor_digest": sha(descriptor),
                    "profile_digest": sha(profile), "policy_digest": sha(merged)}



def validate_types(policy: dict[str, Any]) -> None:
    """The type of every plain value the gates read. A wrong type must not pass as its default or as true: the string
    "false" for allow_device_access would switch device isolation off."""
    for key in ("allow_device_access", "approve_safety_changes", "stack", "refresh_prs", "ci_checks"):
        if key in policy and type(policy[key]) is not bool:
            raise ValueError("Policy " + key + " must be true or false")
    for key, low, high in (("min_free_gb", 0, None), ("max_worktrees", 0, None), ("check_niceness", 0, CHECK_NICENESS_MAX),
                           ("check_jobs", 1, CHECK_JOBS_MAX)):
        if key in policy and (type(policy[key]) is not int or policy[key] < low or (high and policy[key] > high)):
            raise ValueError("Policy " + key + " must be a whole number, at least " + str(low)
                             + (", at most " + str(high) if high else ""))
    longest = NODE_TIMEOUT_SECONDS["ci"] - GATE_MARGIN_SECONDS  # the ci node must outlast its longest wait
    if "ci_wait_seconds" in policy and (type(policy["ci_wait_seconds"]) is not int
                                        or not 0 <= policy["ci_wait_seconds"] <= longest):
        raise ValueError("Policy ci_wait_seconds must be a whole number of seconds, 0.." + str(longest))
    for key in ("target_remote", "target_branch", "spec_file", "requirement_pattern", "publication", "rulings_file"):
        if key in policy and (not isinstance(policy[key], str) or not policy[key]):
            raise ValueError("Policy " + key + " must be a non-empty string")
    if "short_name" in policy and not short_name_valid(policy["short_name"]):
        raise ValueError("Policy " + SHORT_NAME_RULE)
    tools = policy.get("required_tools", [])
    if not isinstance(tools, list) or any(not isinstance(x, str) or not x for x in tools):
        raise ValueError("Policy required_tools must be a list of strings")
    # An entry of another shape would be left out without notice, and with it its checks.
    if "radio" in policy and not isinstance(policy["radio"], dict):
        raise ValueError("Policy radio must be an object")
    if isinstance(policy.get("radios"), list) and any(
            not isinstance(r, dict) or not isinstance(r.get("id"), str) for r in policy["radios"]):
        raise ValueError("Each radio in policy radios must be an object with an id")
    for key in ("spec_file", "rulings_file"):
        name = policy.get(key, "SPEC.md" if key == "spec_file" else "")
        if name and (name.startswith("/") or "\\" in name or ".." in name.split("/")):
            raise ValueError("Policy " + key + " must be a path inside the repository")
    # The specification as globs, for a project with one file per capability (OpenSpec). When set, spec_file is not read.
    files = policy.get("spec_files")
    if "spec_files" in policy and (not isinstance(files, list) or not 1 <= len(files) <= SPEC_FILES_MAX
            or any(not plain_relative(x) for x in files)):
        raise ValueError("Policy spec_files must be a list of 1 to " + str(SPEC_FILES_MAX) + " globs inside the repository")
    # Paths that change with almost every order (issue #194). Never a protected or safety path: those keep their review.
    always = policy.get("always_affected", [])
    if (not isinstance(always, list) or len(always) > ALWAYS_AFFECTED_MAX
            or any(not isinstance(x, str) or not x or x.startswith("/") or ".." in x.split("/") for x in always)):
        raise ValueError("Policy always_affected must be a list of at most " + str(ALWAYS_AFFECTED_MAX)
                         + " globs inside the repository")
    clash = overlapping(always, list(policy.get("protected_paths", [])) + list(policy.get("safety_paths", [])))
    if clash:
        raise ValueError("Policy always_affected must not overlap protected or safety paths: " + "; ".join(clash))
    # Standing rulings settle the owner's decisions (issue #193): only the owner may change them, never a run.
    if policy.get("rulings_file") and not matches(policy["rulings_file"], policy.get("protected_paths", [])):
        raise ValueError("Policy rulings_file must be in protected_paths: only the owner may change standing rulings")


def bench_radio_seconds(policy: dict[str, Any]) -> list[tuple[str, int]]:
    """What radios on the bench host add to the radio node besides their checks' timeouts (docs/bench.md): per bench
    host variable, the bench lock wait and the session's remote steps; per remote check, its kill delay, copy-back
    and cleanup."""
    remote_radios = [r for r in radios(policy) if r.get("host_env")]
    hosts = sorted({str(r["host_env"]) for r in remote_radios})
    wait = bench.setting(policy["bench"], "lock_wait_seconds") if hosts and isinstance(policy.get("bench"), dict) else 0
    return ([item for host in hosts for item in (("bench lock wait " + host, wait), ("bench steps " + host, BENCH_SESSION_SECONDS))]
            + [(str(c.get("id")) + " on the bench host", BENCH_CHECK_SECONDS) for r in remote_radios for c in r["checks"]])


def validate_node_timeouts(policy: dict[str, Any]) -> None:
    """The commands one gate node runs, each for its full timeout, must end before Archon ends the node."""
    def parts(items: list[dict[str, Any]], default: int = 300) -> list[tuple[str, int]]:
        return [(str(item.get("id")), item.get("timeout_seconds", default)) for item in items]
    used = {"checkpoint": ("generate commands, checks and oracle checks", parts(policy.get("generate", []))
                           + parts(policy["checks"]) + parts(oracle_checks(policy))),
            "qa-prepare": ("qa_setup", parts(policy.get("qa_setup", []))),
            "radio": ("radio checks and lock_wait_seconds", [p for radio in radios(policy) for p in (
                parts(radio["checks"], 600) + ([] if radio.get("host_env") else
                                               [("lock wait", radio.get("lock_wait_seconds", 1800))]))]
                      + bench_radio_seconds(policy))}
    over = []
    for node, (label, items) in used.items():
        seconds, limit = sum(s for _, s in items), NODE_TIMEOUT_SECONDS[node] - GATE_MARGIN_SECONDS
        if seconds > limit:
            # Name every command that counts: an oracle check counts with the project checks and is easy to miss.
            over.append("Policy " + label + " can take " + str(seconds) + " s together ("
                        + ", ".join(name + " " + str(s) for name, s in items) + "); the " + node + " node allows "
                        + str(limit) + " s. Lower timeout_seconds by " + str(seconds - limit) + " s in total")
    if over:  # every node at once, so one policy change fixes them all
        raise ValueError(". ".join(over))


def validate_commands(value: Any, label: str, required: bool = False) -> None:
    if not isinstance(value, list) or (required and not value):
        raise ValueError("Policy " + label + " must be a " + ("non-empty " if required else "") + "list")
    ids = set()
    for item in value:
        if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", item["id"])):
            raise ValueError("Policy " + label + " entries need an id of lowercase letters, digits, - or _")
        if item["id"] in ids:
            raise ValueError("Duplicate id in policy " + label + ": " + item["id"])
        ids.add(item["id"])
        safe_argv(item.get("argv"))
        timeout = item.get("timeout_seconds", 300)
        if type(timeout) is not int or not 1 <= timeout <= 7200:
            raise ValueError("timeout_seconds must be 1..7200")


def validate_generate(value: Any) -> None:
    """Commands the gate runs after the implementer and before the commit, outside the agents' sandbox, for files the
    agents cannot produce there (a lockfile, for example). Each names the files it may write."""
    validate_commands(value, "generate")
    for item in value:
        if set(item) - {"id", "argv", "timeout_seconds", "outputs", "when_changed"}:
            raise ValueError("Each generate entry is {id, argv, timeout_seconds, outputs, when_changed}")
        for key, required in (("outputs", True), ("when_changed", False)):
            globs = item.get(key, [])
            if (not isinstance(globs, list) or (required and not globs)
                    or any(not isinstance(g, str) or not g or g.startswith("/") or ".." in g.split("/") for g in globs)):
                raise ValueError("Policy generate " + item["id"] + ": " + key + " must be a " + ("non-empty " if required
                                 else "") + "list of relative paths or globs")


def validate_rest(policy: dict[str, Any]) -> dict[str, Any]:
    for key in ("protected_paths", "safety_paths", "oracle_fixtures", "qa_allowed_executables",
                "safety_requirements", "deny_list_env", "seed_sources"):
        value = policy.get(key, [])
        if not isinstance(value, list) or any(not isinstance(x, str) or not x for x in value):
            raise ValueError("Policy " + key + " must be a list of strings")
    allow = policy.get("leak_allow", [])
    if (not isinstance(allow, list) or len(allow) > LEAK_ALLOW_MAX
            or any(not isinstance(x, str) or len(x) > 16 or not leakguard.CALLSIGN_ANY.fullmatch(x) for x in allow)):
        raise ValueError("Policy leak_allow must be a list of at most " + str(LEAK_ALLOW_MAX)
                         + " callsign-shaped tokens of at most 16 characters")
    literals = policy.get("leak_allow_literals", [])
    if (not isinstance(literals, list) or len(literals) > LEAK_LITERALS_MAX
            or any(not isinstance(x, str) or not 8 <= len(x) <= 200 or "/" not in x or not x.isprintable()
                   or any(c.isspace() for c in x) for x in literals)):
        raise ValueError("Policy leak_allow_literals must be a list of at most " + str(LEAK_LITERALS_MAX)
                         + " exact strings of 8 to 200 printable characters, each with a / and without spaces")
    trailers = policy.get("commit_trailers", [])
    keys = [x if isinstance(x, str) else x.get("key") if isinstance(x, dict) else None
            for x in (trailers if isinstance(trailers, list) else [None])]
    if (not isinstance(trailers, list) or len(trailers) > TRAILERS_MAX or len(set(map(str, keys))) != len(keys)
            or any(not isinstance(k, str) or not TRAILER_KEY.fullmatch(k) for k in keys)
            or any(isinstance(x, dict) and (set(x) - {"key", "pattern"} or not valid_pattern(x.get("pattern")))
                   for x in trailers)):
        raise ValueError("Policy commit_trailers must be a list of at most " + str(TRAILERS_MAX) + " entries with distinct"
                         " trailer keys: a key (a letter A-Z and then up to 39 letters, digits or hyphens), or {key,"
                         " pattern} with a regular expression of at most 200 characters that the whole value must match")
    if not policy.get("qa_allowed_executables"):
        raise ValueError("Policy qa_allowed_executables must name the executables QA tests may use")
    if set(policy["qa_allowed_executables"]) & SHELLS:
        raise ValueError("Shells are not allowed QA executables")
    if policy.get("publication", "pull-request") not in ("pull-request", "push", "none"):
        raise ValueError("Policy publication must be pull-request, push or none")
    if type(policy.get("max_rounds", 4)) is not int or not 1 <= policy.get("max_rounds", 4) <= MAX_ROUNDS_TOP:
        raise ValueError("Policy max_rounds must be 1.." + str(MAX_ROUNDS_TOP))
    if type(policy.get("max_qa_retries", 2)) is not int or not 0 <= policy.get("max_qa_retries", 2) <= MAX_QA_RETRIES_TOP:
        raise ValueError("Policy max_qa_retries must be 0.." + str(MAX_QA_RETRIES_TOP))
    if type(policy.get("max_review_rounds", 2)) is not int or not 0 <= policy.get("max_review_rounds", 2) <= MAX_REVIEW_ROUNDS_TOP:
        raise ValueError("Policy max_review_rounds must be 0.." + str(MAX_REVIEW_ROUNDS_TOP))
    for key, default, top in (("approve_over_requirements", APPROVE_OVER_REQUIREMENTS, 20),
                              ("approve_over_affected_paths", APPROVE_OVER_AFFECTED_PATHS, 200)):
        if type(policy.get(key, default)) is not int or not 0 <= policy.get(key, default) <= top:
            raise ValueError("Policy " + key + " must be 0.." + str(top))
    for key in ("target_remote", "target_branch"):
        if not re.fullmatch(r"[A-Za-z0-9._/-]+", str(policy.get(key, "x"))) or ".." in str(policy.get(key, "")):
            raise ValueError("Invalid " + key)
    oracle = policy.get("oracle", {"enabled": False})
    if not isinstance(oracle, dict) or not isinstance(oracle.get("enabled", False), bool):
        raise ValueError("Policy oracle must be {enabled, source_env}")
    if "oracles" in policy and ("oracle" in policy or "oracle_checks" in policy or "oracle_fixtures" in policy):
        raise ValueError("Use either oracles (a list) or oracle with oracle_checks and oracle_fixtures, not both")
    entries = policy.get("oracles", [])
    if not isinstance(entries, list):
        raise ValueError("Policy oracles must be a list")
    seen: set[str] = {c["id"] for c in policy["checks"]}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) - {"id", "source_env", "runner_env", "fixtures", "checks", "deny_list_env"}:
            raise ValueError("Each oracle is {id, source_env, runner_env, fixtures, checks, deny_list_env}")
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,30}", str(entry.get("id", ""))):
            raise ValueError("Oracle ids are lowercase words: " + str(entry.get("id")))
        for key in ("fixtures", "deny_list_env"):
            if not isinstance(entry.get(key, []), list) or any(not isinstance(x, str) or not x for x in entry.get(key, [])):
                raise ValueError("Oracle " + entry["id"] + ": " + key + " must be a list of strings")
        validate_commands(entry.get("checks", []), "oracle " + entry["id"] + " checks")
        if "runner_env" in entry and not re.fullmatch(r"[A-Z][A-Z0-9_]*", str(entry["runner_env"])):
            raise ValueError("Oracle " + entry["id"] + " runner_env must name an environment variable (A-Z, 0-9, _)")
    ids = [e["id"] for e in entries]
    if len(ids) != len(set(ids)):
        raise ValueError("Oracle ids must be unique")
    for entry in oracles(policy):
        if entry["source_env"] is not None and not re.fullmatch(r"[A-Z][A-Z0-9_]*", str(entry["source_env"])):
            raise ValueError("Oracle " + entry["id"] + " needs source_env: the variable that holds its local path or repository reference")
        for check in entry["checks"]:
            if check["id"] in seen:
                raise ValueError("Check ids must be unique across checks and oracle checks: " + check["id"])
            seen.add(check["id"])
    if "radio" in policy and "radios" in policy:
        raise ValueError("Use either radio (one radio) or radios (a list), not both")
    if not isinstance(policy.get("radios", []), list):
        raise ValueError("Policy radios must be a list")
    radio_ids: set[str] = set()
    for radio in radios(policy):
        name = "radio " + radio["id"]
        if set(radio) - {"id", "port_env", "setup", "checks", "lock_wait_seconds", "host_env", "checkouts_env"}:
            raise ValueError("Each radio is {id, port_env, setup, checks, lock_wait_seconds, host_env, checkouts_env}")
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,30}", radio["id"]) or radio["id"] in radio_ids:
            raise ValueError("Radio ids must be unique lowercase words: " + radio["id"])
        radio_ids.add(radio["id"])
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", str(radio.get("port_env", ""))):
            raise ValueError(name + " needs port_env: the variable that holds its serial device path")
        # A radio on the bench host (docs/bench.md): both variables, or neither.
        if ("host_env" in radio) != ("checkouts_env" in radio):
            raise ValueError(name + " on the bench host needs both host_env and checkouts_env")
        if "host_env" in radio and not isinstance(policy.get("bench"), dict):
            raise ValueError(name + " on the bench host needs the policy's bench key: the bench lock is in its jobs folder")
        for key in ("host_env", "checkouts_env"):
            if key in radio and not re.fullmatch(r"[A-Z][A-Z0-9_]*", str(radio[key])):
                raise ValueError(name + " " + key + " must name an environment variable (A-Z, 0-9, _)")
        if not isinstance(radio.get("setup", ""), str) or not radio.get("setup", "").strip():
            raise ValueError(name + " needs setup: how the operator connects and prepares it")
        validate_commands(radio.get("checks"), name + " checks", required=True)
        for check in radio["checks"]:
            if set(check) - {"id", "argv", "timeout_seconds", "writes", "operator"} or not isinstance(check.get("writes", False), bool):
                raise ValueError("Radio checks are {id, argv, timeout_seconds, writes, operator}")
            if not isinstance(check.get("operator", ""), str):
                raise ValueError("Radio check " + check["id"] + ": operator must be the text of the operator's physical steps")
            if "{port}" not in check["argv"]:
                raise ValueError("Radio check " + check["id"] + " must pass the port as the argument {port}")
            if check["id"] in seen:
                raise ValueError("Check ids must be unique across all checks: " + check["id"])
            seen.add(check["id"])
        if not isinstance(radio.get("lock_wait_seconds", 1800), int) or not 0 <= radio.get("lock_wait_seconds", 1800) <= 14400:
            raise ValueError("lock_wait_seconds must be 0..14400")
    def uses(items: Any, placeholder: str) -> bool:
        return any(placeholder in a for item in items or [] for a in item.get("argv", []))
    others = [*policy["checks"], *policy.get("qa_setup", []), *policy.get("generate", []),
              *(c for r in radios(policy) for c in r["checks"])]
    for placeholder in ("{oracle}", ORACLE_RUNNER):
        if uses(others, placeholder):
            raise ValueError(placeholder + " may appear only in an oracle's own checks")
    for entry in oracles(policy):
        if entry["source_env"] is None and uses(entry["checks"], "{oracle}"):
            raise ValueError("Oracle " + entry["id"] + " uses {oracle} but has no source_env")
        if any(ORACLE_RUNNER in a and a != ORACLE_RUNNER for c in entry["checks"] for a in c["argv"]):
            raise ValueError("Oracle " + entry["id"] + ": " + ORACLE_RUNNER + " must be a whole argument of a check")
        if entry["runner_env"] is None and uses(entry["checks"], ORACLE_RUNNER):
            raise ValueError("Oracle " + entry["id"] + " uses " + ORACLE_RUNNER + " but has no runner_env")
    if radios(policy) and not any(e["checks"] for e in oracles(policy)):
        raise ValueError("Radio checks need oracle checks: a candidate is validated against the oracle before it reaches the radio")
    if desk_ids(policy) and not deny_envs(policy):
        raise ValueError("An oracle desk needs deny_list_env, so its answers can be filtered")
    try:
        pattern = re.compile(policy.get("requirement_pattern", r"R\d+[a-z]?"))
    except re.error as exc:
        raise ValueError("Invalid requirement_pattern: " + str(exc))
    if pattern.groups:
        # The gate reads each whole match as one ID. With a capture group of its own the matches are tuples.
        raise ValueError("requirement_pattern must not have capture groups; write a group as (?:...)")
    for key in ("protected_paths", "safety_paths"):
        for glob in policy.get(key, []):
            if not isinstance(glob, str) or not glob or glob.startswith("/") or ".." in glob.split("/"):
                raise ValueError("Invalid " + key + " entry: " + repr(glob))
            if glob.endswith("/*"):
                # Globs are segment-aware: dir/* is only the files directly in dir. Make the intent explicit.
                raise ValueError(key + " entry " + glob + " covers only the files directly in its folder; write "
                                 + glob[:-1] + "** for the whole tree, or name the files")
    for pattern in fixture_globs(policy):
        if not any(matches(pattern, [p]) or pattern == p for p in policy.get("protected_paths", [])):
            raise ValueError("Oracle fixtures must also be protected paths: " + pattern)
    return policy


def withheld_text(leaks: list[dict[str, Any]]) -> str:
    """Files the leak filter withheld, each with its reason codes. Never the matched text."""
    return "; ".join(x["file"] + " (" + "/".join(x["reasons"]) + ")" for x in leaks[:10])


def key_fingerprint(path: str) -> str:
    """The SHA256 fingerprint of an SSH key file, private or public."""
    listed = execute(["ssh-keygen", "-lf", path], Path(path).parent, 30)
    fingerprint = (listed["stdout"].split() + ["", ""])[1] if listed["exit_code"] == 0 else ""
    if not fingerprint.startswith("SHA256:"):
        raise ValueError("The automation key cannot be read (it must be an unencrypted SSH key)")
    return fingerprint


def safe_argv(argv: Any) -> None:
    if not isinstance(argv, list) or not argv or any(not isinstance(x, str) or not x for x in argv):
        raise ValueError("Commands must be non-empty argv arrays")
    if Path(argv[0]).name.lower() in SHELLS:
        raise ValueError("Shell commands are not accepted; use direct argv")


# Every PR this pack opens names its run in the body (see pr_body). Stacking finds its sibling PRs by that line, not by
# branch names, which Archon may change between versions.
RUN_MARKER = re.compile(r"^radio-cps-factory run `[^`\s]+`", re.M)


def radios(policy: dict[str, Any]) -> list[dict[str, Any]]:
    """Every radio of a policy. The single form (radio) is one radio with the id "default"."""
    if "radios" in policy:
        return [r for r in policy["radios"] if isinstance(r, dict) and "id" in r] if isinstance(policy["radios"], list) else []
    return [{"id": "default", **policy["radio"]}] if isinstance(policy.get("radio"), dict) else []


def radio_port_problems(policy: dict[str, Any], ids: set[str] | None = None) -> list[str]:
    """Radios whose port variable does not hold a serial device path, and radios on the bench host whose bench
    variables are not set. Only the variables: the operator connects the radio at the session, so the device itself
    may be missing until then."""
    problems = []
    for r in radios(policy):
        if ids is not None and r["id"] not in ids:
            continue
        if not PORT_PATTERN.fullmatch(os.environ.get(r["port_env"], "")):
            problems.append(r["port_env"] + " is not set to a serial device (/dev/cu.* or /dev/tty.* on macOS; "
                            "/dev/ttyUSB*, /dev/ttyACM* or /dev/serial/by-id/* on Linux); set it in ~/.archon/.env")
        if r.get("host_env"):
            try:
                bench_radio(policy, r)
            except ValueError as exc:
                problems.append(str(exc))
    return problems


# ---------------------------------------------------------------- radios on the bench host (docs/bench.md)

class BenchRadio(NamedTuple):
    """Where a radio on the bench host is: the SSH alias, the checkouts folder, the jobs folder (the bench lock) and
    the port path, all on the bench host."""
    alias: str
    checkouts: str
    jobs: str
    port: str


def unset_machine_variable(name: str, role: str) -> str:
    """The problem for a machine variable that is not set. It names the variable, never a value."""
    return ("The machine variable " + name + " (" + role + ") is not set; set it in ~/.archon/.env, then restart "
            "`archon serve` and the wake watcher (`archon workflow wake --watch`): a running server reads that file "
            "only when it starts")


def bench_radio(policy: dict[str, Any], radio: dict[str, Any]) -> BenchRadio:
    """The bench values of a radio with host_env, from the machine's variables. Problems name variables, never values."""
    bench_policy = policy.get("bench") if isinstance(policy.get("bench"), dict) else {}
    names = {"alias": radio.get("host_env"), "checkouts": radio.get("checkouts_env"), "jobs": bench_policy.get("jobs_env")}
    values = {}
    for key, env in names.items():
        value = os.environ.get(env, "").strip() if isinstance(env, str) else ""
        try:
            values[key] = remote.check_alias(value) if key == "alias" else remote.check_path(value).rstrip("/")
            if not values[key]:
                raise ValueError
        except ValueError:
            raise ValueError(str(env) + (" is not set to an SSH host alias of the bench host" if key == "alias"
                                         else " is not set to an absolute path on the bench host")
                             + "; set it in ~/.archon/.env") from None
    return BenchRadio(values["alias"], values["checkouts"], values["jobs"], os.environ.get(radio["port_env"], ""))


# Archon run states (archon workflow get <run-id> --json). Only these count as ended; anything else counts as live.
ENDED_RUN_STATES = frozenset(("completed", "failed", "cancelled"))


def run_is_live(run_id: str) -> bool:
    """True while a run is running, paused or pending on this Archon install (read-only: archon workflow get). A
    stale bench lock is removed only when this is False, so every doubt answers True: a malformed run ID, an archon
    that does not run or does not answer, an answer of an unknown form, an unknown state. A run this install does not
    know (not_found) has ended here."""
    if not isinstance(run_id, str) or not remote.RUN_ID.fullmatch(run_id) or run_id.startswith("-"):
        return True  # also never an option to archon
    try:
        command = NativeState(Path.cwd(), "x").command
        found = subprocess.run([*command, "workflow", "get", run_id, "--json"], stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        answer = json.loads(found.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return True
    if not isinstance(answer, dict):
        return True
    if found.returncode != 0:
        return not (answer.get("ok") is False and answer.get("error") == "not_found" and answer.get("runId") == run_id)
    return not (answer.get("id") == run_id and answer.get("status") in ENDED_RUN_STATES)


def bench_checkout_name(cwd: Path, policy: dict[str, Any]) -> str:
    """The project's folder name below the checkouts folder: the target repository's name and a short hash of its
    remote URL (of its first commit without a remote), so two projects of one name do not share a clone."""
    url = execute(["git", "remote", "get-url", policy.get("target_remote", "origin")], cwd)
    key = url["stdout"].strip() if url["exit_code"] == 0 else ""
    if not key:
        key = execute(["git", "rev-list", "--max-parents=0", "HEAD"], cwd)["stdout"].split("\n")[0].strip()
    base = re.sub(r"\.git$", "", re.split(r"[/:]", key.rstrip("/"))[-1]) if url["exit_code"] == 0 else "project"
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip(".-")[:40] or "project"
    return base + "-" + hashlib.sha256(key.encode()).hexdigest()[:12]


REMOTE_CALL_SECONDS = 120  # each bench host step around a radio check: probe, sync, copy back, clean up
BUNDLE_SECONDS = 600  # each of: bundle the commit, write the bundle to the bench host, fetch it into the clone
SYNC_SECONDS = REMOTE_CALL_SECONDS + 3 * BUNDLE_SECONDS  # the longest sync_bench_checkout: the folder, the bundle steps
KILL_AFTER_SECONDS = 30  # a remote check that ignores SIGTERM at its timeout gets SIGKILL this much later
# What one bench host adds to the radio node besides the checks and the lock wait (validate_node_timeouts): taking
# the lock (one 60 s call and a 5 s poll beyond the wait), releasing it (read and remove, 60 s each), the probe
# (30 s and 60 s), bringing the commit to the clone, the state of the clone, removing the output folder.
BENCH_SESSION_SECONDS = 65 + 120 + 90 + SYNC_SECONDS + 2 * REMOTE_CALL_SECONDS
# What each remote check adds to its own timeout: the kill delay, the local margin, copying back, removing {out}.
BENCH_CHECK_SECONDS = 2 * KILL_AFTER_SECONDS + 2 * REMOTE_CALL_SECONDS
RADIO_OUTPUT_MAX = 256 * 1024 * 1024  # bytes a remote radio check may leave in {out}

# Exit 3: no bwrap on the bench host. Exit 4: bwrap cannot isolate there. Exit 5: no device at the port path ($1).
# Exit 6: no coreutils timeout that takes --kill-after.
PROBE_SCRIPT = ('command -v bwrap >/dev/null 2>&1 || exit 3; bwrap --bind / / --dev /dev -- true >/dev/null 2>&1 '
                '|| exit 4; timeout --kill-after=1 10 true >/dev/null 2>&1 || exit 6; '
                '[ -z "$1" ] || [ -e "$1" ] || exit 5')
PROBE_PROBLEMS = {3: "has no bubblewrap (bwrap); remote radio checks need it",
                  4: "cannot isolate devices with bubblewrap (unprivileged user namespaces may be disabled)",
                  5: "has no device at the radio's port path; the radio is not attached",
                  6: "has no coreutils timeout with --kill-after; remote radio checks need it to end at their timeout"}

# Brings the bundle $2 into the clone $1 (made on first use), checks out exactly the commit $3 and removes everything
# else. The project's hooks and file monitors never run here. The bundle is removed in every case.
SYNC_SCRIPT = ("d=$1; b=$2; s=$3; trap 'rm -f -- \"$b\"' EXIT; "
               'g() { git -c core.hooksPath=/dev/null -c core.fsmonitor=false -C "$d" "$@"; }; '
               '[ -d "$d/.git" ] || git init -q -- "$d" >/dev/null || exit 3; '
               'g fetch -q --no-tags "$b" "+HEAD:refs/rcf/check" || exit 4; '
               '[ "$(g rev-parse --verify -q "refs/rcf/check^{commit}")" = "$s" ] || exit 5; '
               'g checkout -q --detach --force "$s" || exit 6; g clean -ffdxq || exit 6')

# Runs one radio check ($5...) in the clone $1 under bubblewrap, with an empty /dev and only the port $2 bound (by
# its real path and by the configured one, as isolation_prefix does on Linux). $3 is a new, empty {out} folder. $4 is
# its timeout: coreutils timeout runs bwrap, sends SIGTERM to the whole process group at the timeout and SIGKILL
# KILL_AFTER_SECONDS later; bwrap's --die-with-parent then ends the check. It runs outside the sandbox, so it also
# bounds the sandbox setup, and it ends the check on the bench host even when the gate that started it was killed
# and nobody waits for the SSH call any more.
RUN_SCRIPT = ('d=$1; p=$2; o=$3; t=$4; shift 4; rm -rf -- "$o" && mkdir -p -- "$o" && cd -- "$d" '
              '&& r=$(readlink -f -- "$p") || exit 125; '
              'if [ "$r" = "$p" ]; then set -- --dev-bind "$r" "$r" -- "$@"; '
              'else set -- --dev-bind "$r" "$r" --dev-bind "$r" "$p" -- "$@"; fi; '
              'exec timeout --kill-after=' + str(KILL_AFTER_SECONDS) + ' "$t" '
              'bwrap --die-with-parent --bind / / --dev /dev "$@"')

# Prints the clone's changes ($1): what a radio check left in the checkout.
STATUS_SCRIPT = 'git -c core.hooksPath=/dev/null -c core.fsmonitor=false -C "$1" status --porcelain --untracked-files=all'


def bench_host_problem(alias: str, port: str = "") -> str:
    """Why the bench host cannot run remote radio checks ("" when it can): SSH, bubblewrap, and the port when given."""
    if remote.run(alias, ["true"], 30)["exit_code"] != 0:
        return "does not answer over SSH"
    probe = remote.run(alias, ["sh", "-c", PROBE_SCRIPT, "sh", port], 60)
    if probe["exit_code"] == 0:
        return ""
    return PROBE_PROBLEMS.get(probe["exit_code"], "failed the bubblewrap check (" + str(probe["exit_code"]) + ")")


class bench_lock:
    """The bench lock (docs/bench.md) for remote radio checks: taken on entry (purpose radio-check, holder this run),
    released on exit, also after a failure. Entry returns "" when taken, else why not."""
    def __init__(self, place: BenchRadio, run_id: str, wait_seconds: int, record: dict[str, Any]):
        self.place, self.run_id, self.wait, self.record = place, run_id, wait_seconds, record
        self.taken = False

    def __enter__(self) -> str:
        owner = {"run_id": self.run_id, "job_id": None, "purpose": "radio-check", "taken_at": now()}
        try:
            took = remote.take_lock(self.place.alias, self.place.jobs, owner, run_is_live, self.wait)
        except ValueError as exc:
            return str(exc)
        self.taken = True
        if took.get("stale_removed"):
            self.record.setdefault("bench_lock_stale_removed", []).append(took["stale_removed"])
        if took.get("stale_jobs") or took.get("stale_jobs_refused"):
            for key, value in remote.stale_job_record(remote.clean_stale_jobs(
                    self.place.alias, self.place.jobs, took)).items():
                self.record[key] = value
        self.record.update(remote.orphan_job_record(remote.scan_orphan_jobs(
            self.place.alias, self.place.jobs, self.run_id, None, run_is_live)))
        return ""

    def __exit__(self, *exc: Any) -> None:
        if not self.taken:
            return
        try:
            released = remote.release_lock(self.place.alias, self.place.jobs, self.run_id)
        except ValueError:
            released = False
        if not released:
            self.record["bench_lock_released"] = False


def sync_bench_checkout(cwd: Path, alias: str, checkouts: str, name: str, commit: str) -> str:
    """Bring commit (the checkout's HEAD), with its history, to the clone <checkouts>/<name> on the bench host, checked
    out detached and clean. For the radio gate and for a bench batch that uses {checkout}; the caller holds the bench
    lock. Returns "" or the problem."""
    head = execute(["git", "rev-parse", "HEAD"], cwd)["stdout"].strip()
    if head != commit:
        return "the checkout is not at the expected commit"
    made = remote.run(alias, ["mkdir", "-p", "--", checkouts], REMOTE_CALL_SECONDS)
    if made["exit_code"] != 0:
        return str(remote.failure(made, "Creating the checkouts folder failed"))
    with tempfile.TemporaryDirectory(prefix="rcf-bundle-") as tmp:
        bundle = Path(tmp) / "check.bundle"
        if execute(["git", "bundle", "create", str(bundle), "HEAD"], cwd, BUNDLE_SECONDS)["exit_code"] != 0:
            return "git could not bundle the commit"
        target = checkouts + "/." + name + ".bundle"
        try:
            remote.write_file(alias, target, bundle.read_bytes(), timeout=BUNDLE_SECONDS)
        except ValueError as exc:
            return str(exc)
    synced = remote.run(alias, ["sh", "-c", SYNC_SCRIPT, "sh", checkouts + "/" + name, target, commit], BUNDLE_SECONDS)
    if synced["exit_code"] == 5:
        return "the bench checkout did not receive the commit"
    if synced["exit_code"] != 0:
        return str(remote.failure(synced, "Updating the bench checkout failed"))
    return ""


def parse_seed(seed: Any, paths: Any) -> tuple[str, str, list[str]]:
    """The run inputs seed (<project key>@<full commit SHA>) and seed_paths (paths or globs, comma or newline
    separated) as (key, sha, patterns). Fails closed on anything else."""
    match = re.fullmatch(r"([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*)@([0-9a-f]{40})", str(seed).strip())
    if not match or ".." in match.group(1):
        raise ValueError("Input seed must be <registered project key>@<full 40-character commit SHA>")
    patterns = [p.strip() for p in re.split(r"[,\n]", str(paths or "")) if p.strip()]
    if not patterns:
        raise ValueError("Input seed_paths must name at least one path or glob of the seed project")
    if len(patterns) > SEED_MAX_PATTERNS:
        raise ValueError("Input seed_paths has more than " + str(SEED_MAX_PATTERNS) + " entries")
    for p in patterns:
        if not plain_relative(p):
            raise ValueError("Seed path must be relative to the seed project, without . or .. segments: " + p)
    return match.group(1), match.group(2), patterns


class deferred_signals:
    """While a radio transfer runs, a cancel (SIGTERM, SIGINT, SIGHUP) is noted, not acted on: the transfer
    finishes first, with the lock held; then the gate stops."""
    SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)

    def __enter__(self) -> "deferred_signals":
        self.received: int | None = None
        self.previous = {s: signal.signal(s, self.note) for s in self.SIGNALS}
        return self

    def note(self, signum: int, frame: Any) -> None:
        self.received = signum

    def __exit__(self, *exc: Any) -> None:
        for s, handler in self.previous.items():
            signal.signal(s, handler)


def run_radio_command(argv: list[str], cwd: Path, timeout: int, device: str, keep_fds: tuple[int, ...],
                      secrets: Secrets | None = None, limits: dict[str, Any] | None = None) -> dict[str, Any]:
    """One radio check: only the radio's port open, as execute(isolate=True). Unlike execute(), nothing but its own
    timeout stops it. It runs in its own session, so a signal to the node's process group does not reach it, and it
    holds the radio locks too (keep_fds): the lock stays held while it runs, even when the gate is killed."""
    safe_argv(argv)
    secrets = secrets or Secrets()
    limits = limits or {"nice": 0, "env": {}}
    prefix = isolation_prefix(False, device, secrets.paths)
    started = now()
    process = subprocess.Popen([*prefix, *nice_prefix(limits["nice"]), *argv], cwd=cwd,
                               env={**child_env(secrets), **sandbox_env(prefix), **limits["env"], "GIT_TERMINAL_PROMPT": "0"},
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        errors="replace", start_new_session=True, pass_fds=keep_fds)
    timed_out = False
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        stdout, stderr = stop_timed_out(process)
    return {"argv": argv, "isolated": bool(prefix), "started_at": started,
            "exit_code": None if timed_out else process.returncode, "timed_out": timed_out,
            "stdout": stdout, "stderr": stderr}


def radio_checks_for(requirements: list[dict[str, Any]], policy: dict[str, Any]) -> list[dict[str, Any]]:
    """The radio checks the specification's requirements verify with (radio:<id>), each with its radio, in policy order."""
    wanted = {str(r.get("verification", ""))[6:] for r in requirements if str(r.get("verification", "")).startswith("radio:")}
    return [{**c, "radio": r["id"]} for r in radios(policy) for c in r["checks"] if c["id"] in wanted]


def validated_by(policy: dict[str, Any]) -> str:
    """What a validated round passed, naming oracle checks only when the project has them."""
    return "checks, oracle checks and independent QA" if any(e["checks"] for e in oracles(policy)) else "checks and independent QA"


def coverage_after_radio(status: str, requirement: dict[str, Any], verdict: dict[str, Any]) -> str:
    if status != "PENDING":
        return status
    code = (verdict.get("radio") or {}).get("checks", {}).get(str(requirement.get("verification", ""))[6:])
    return "PASS (radio)" if code == 0 else "FAIL (radio)"


def radio_session_text(policy: dict[str, Any], used: list[dict[str, Any]]) -> str:
    """What the operator must prepare and do, radio by radio and check by check, in the order the checks run."""
    lines, number = [], 0
    for radio in radios(policy):
        checks = [c for c in used if c["radio"] == radio["id"]]
        if not checks:
            continue
        lines.append(("Radio `" + radio["id"] + "`. " if radio["id"] != "default" else "")
                     + ("It is on the bench host; the checks run there. " if radio.get("host_env") else "")
                     + "Setup: " + radio["setup"].strip())
        lines.append("Radio checks, in this order:")
        for check in checks:
            number += 1
            lines.append(str(number) + ". `" + check["id"] + "`" + (" (writes to the radio)" if check.get("writes") else " (read only)")
                         + ", up to " + str(check.get("timeout_seconds", 600) // 60) + " min"
                         + (": " + check["operator"].strip() if check.get("operator", "").strip() else ""))
    return "\n".join(lines)


def bench_radio_problems(policy: dict[str, Any]) -> list[str]:
    """Preflight of the radios on the bench host whose host variable is set: SSH answers (true) and bubblewrap
    isolates there. One probe per host."""
    problems, probed = [], {}
    for radio in radios(policy):
        if not radio.get("host_env") or not os.environ.get(radio["host_env"], "").strip():
            continue
        label = "Radio " + ("`" + radio["id"] + "` " if radio["id"] != "default" else "") + "on the bench host: "
        try:
            place = bench_radio(policy, radio)
        except ValueError as exc:
            problems.append(label + str(exc))
            continue
        if place.alias not in probed:
            probed[place.alias] = bench_host_problem(place.alias)
        if probed[place.alias]:
            problems.append(label + "the host in " + radio["host_env"] + " " + probed[place.alias])
    return problems


def run_bench_radio_check(place: BenchRadio, name: str, check: dict[str, Any], out: Path) -> dict[str, Any]:
    """One radio check on the bench host, in the project's clone, under bubblewrap with only the radio's port bound.
    {port} is the port path on the bench host, {out} a new folder there; its files are copied back into out (the
    check's folder in the run's artifacts) and removed there. Returns what run_radio_command returns, plus
    copy_problem ("" when the outputs arrived)."""
    clone, out_root = place.checkouts + "/" + name, place.checkouts + "/." + name + ".out"
    target = out_root + "/" + check["id"]
    argv = [place.port if a == "{port}" else target if a == "{out}" else a.replace("{out}", target) for a in check["argv"]]
    started = now()
    seconds = check.get("timeout_seconds", 600)
    # The bench host ends the check (timeout, exit 124, or 137 after SIGKILL); the SSH call waits a little longer.
    ran = remote.run(place.alias, ["sh", "-c", RUN_SCRIPT, "sh", clone, place.port, target, str(seconds), *argv],
                     seconds + 2 * KILL_AFTER_SECONDS)
    copy_problem = ""
    try:
        remote.fetch(place.alias, out_root, [check["id"]], out.parent, RADIO_OUTPUT_MAX, REMOTE_CALL_SECONDS)
    except ValueError as exc:
        copy_problem = str(exc)
    out.mkdir(parents=True, exist_ok=True)
    remote.run(place.alias, ["rm", "-rf", "--", target], REMOTE_CALL_SECONDS)
    return {"argv": argv, "isolated": True, "started_at": started, "exit_code": ran["exit_code"],
            "timed_out": ran["timed_out"] or ran["exit_code"] in (124, 137), "stdout": ran["stdout"], "stderr": ran["stderr"], "copy_problem": copy_problem}


class radio_lock:
    """One run at a time per radio, machine-wide. The kernel releases the lock when the holder dies."""
    def __init__(self, port: str, wait_seconds: int):
        home = archon_home()
        self.path = home / "radio-cps-factory" / "locks" / (hashlib.sha256(port_key(port).encode()).hexdigest()[:16] + ".lock")
        self.wait = wait_seconds

    def __enter__(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.path, "w")
        return wait_for_flock(self.handle, self.wait, 2)

    def __exit__(self, *exc: Any) -> None:
        self.handle.close()


def oracles(policy: dict[str, Any]) -> list[dict[str, Any]]:
    """Every oracle of a policy as {id, source_env, runner_env, fixtures, checks, deny_list_env}. The single-oracle
    form (oracle + oracle_checks + oracle_fixtures) is one oracle with id "default" and no runner_env. source_env is
    None when the project has fixtures and checks but no oracle desk."""
    if "oracles" in policy:
        return [{"id": e["id"], "source_env": e.get("source_env"), "runner_env": e.get("runner_env"), "fixtures": e.get("fixtures", []),
                 "checks": e.get("checks", []), "deny_list_env": e.get("deny_list_env", [])} for e in policy["oracles"]]
    single = policy.get("oracle") or {}
    if not (single.get("enabled") or policy.get("oracle_checks") or policy.get("oracle_fixtures")):
        return []
    return [{"id": "default", "source_env": single.get("source_env", "") if single.get("enabled") else None, "runner_env": None,
             "fixtures": policy.get("oracle_fixtures", []), "checks": policy.get("oracle_checks", []), "deny_list_env": []}]


def oracle_checks(policy: dict[str, Any]) -> list[dict[str, Any]]:
    return [{**check, "oracle": entry["id"]} for entry in oracles(policy) for check in entry["checks"]]


def fixture_globs(policy: dict[str, Any]) -> list[str]:
    return [g for entry in oracles(policy) for g in entry["fixtures"]]


def deny_envs(policy: dict[str, Any]) -> list[str]:
    """Every deny list applies everywhere: a term from one oracle's family is blocked in all output."""
    return sorted(set(policy.get("deny_list_env", [])) | {v for e in oracles(policy) for v in e["deny_list_env"]})


def signing_paths() -> list[str]:
    """The private key's folder, or the key alone when the folder is the home directory or the root, and the identity
    file. Empty when no identity is configured. A configured identity that cannot be read is an error: fail closed."""
    config = os.environ.get("FACTORY_SIGNING_CONFIG")
    if not config:
        return []
    config_path = Path(config).expanduser()
    try:
        key = Path(read_identity(config)["private_key"]).expanduser()
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError("The signing identity cannot be read, so its folder cannot be denied to commands") from None
    paths = [str(config_path), str(key)]
    folder = key.parent
    if folder.resolve() not in (Path.home().resolve(), Path("/")):
        paths.append(str(folder))
    return paths


def job_key_paths() -> list[str]:
    """The bench job signing key (docs/bench.md, "Job signing key") when it is set and exists. The file alone: its
    folder may be ~/.ssh, which project checks may need."""
    value = os.environ.get(bench.JOB_KEY_ENV, "").strip()
    if not value or not Path(value).expanduser().exists():
        return []
    return [str(Path(value).expanduser())]


def deny_files(policy: dict[str, Any]) -> list[str]:
    """The files that deny-list variables name. A variable that holds patterns, not a path, adds nothing."""
    found = []
    for name in deny_envs(policy):
        value = os.environ.get(name, "").strip()
        if value and len(value) < 1024 and Path(value).expanduser().is_file():
            found.append(str(Path(value).expanduser()))
    return found


def secrets_for(policy: dict[str, Any], keep_env: str | None = None, cwd: Path | None = None) -> Secrets:
    """What commands the implementer wrote or influences must not reach: the factory's signing identity and
    credentials, the bench job signing key, every deny-list, oracle source and oracle runner variable, the radio port
    variables (except keep_env, the port of the radio that check works with), the bench variables, the folders and files those name, and Archon's environment
    files (of the checkout at cwd, by default the process's folder). Network access stays. Paths are added unresolved
    and resolved, because a sandbox matches the real path."""
    env = set(SECRET_ENVS) | set(deny_envs(policy)) | {e[key] for e in oracles(policy) for key in ("source_env", "runner_env") if e[key]}
    env |= {r["port_env"] for r in radios(policy)}
    # The bench variables (docs/bench.md): the gates use them; commands never need the bench host's name or paths.
    env |= {r[key] for r in radios(policy) for key in ("host_env", "checkouts_env") if isinstance(r.get(key), str)}
    if isinstance(policy.get("bench"), dict):
        env |= {policy["bench"][key] for key in bench.ENV_KEYS if isinstance(policy["bench"].get(key), str)}
    env.discard(keep_env)
    paths: list[str] = []
    for path in [*signing_paths(), *job_key_paths(), *app_key_paths(), *deny_files(policy), *archon_env_files(cwd)]:
        for name in (os.path.abspath(path), os.path.realpath(path)):
            if os.path.exists(name) and name not in paths:
                paths.append(name)
    return Secrets(frozenset(env), tuple(paths))


def archon_home() -> Path:
    """Archon's home, resolved as Archon resolves it: ARCHON_HOME, else ARCHON_INSTALL_HOME, else ~/.archon. A blank
    value counts as unset: Archon 0.20 gives agent node shells an empty ARCHON_HOME and the home in ARCHON_INSTALL_HOME,
    and an empty path would be the working directory."""
    for name in ("ARCHON_HOME", "ARCHON_INSTALL_HOME"):
        value = os.environ.get(name, "").strip()
        if value:
            return Path(value).expanduser()
    return Path.home() / ".archon"


def archon_command() -> list[str]:
    configured = os.environ.get("ARCHON_CLI_COMMAND")
    command = json.loads(configured) if configured else ["archon"]
    if not isinstance(command, list) or not all(isinstance(x, str) for x in command):
        raise ValueError("ARCHON_CLI_COMMAND must be a JSON argv array")
    return command


# Typed forge operations (issue #201). The credential is the one of the machine's Archon forge config, not
# FACTORY_GH_TOKEN, so every call goes through forge_call(), which first proves that both name the same account.
FORGE_SECONDS = 120
FORGE_MEMO: dict[tuple[str, ...], Any] = {}  # one gate process reads each login and repository once


def archon_forge(cwd: Path, op: str, request: dict[str, Any]) -> Any:
    """The Python port of the engine's forge(): one `archon forge <op>`, with the request in a private file so that
    authored text stays out of argv. Returns the operation's value. Every other answer is a ValueError; nothing is
    retried and no other credential or tool is tried."""
    with tempfile.NamedTemporaryFile("w", prefix="rcf-forge-", suffix=".json", encoding="utf-8") as data:
        json.dump(request, data)
        data.flush()
        try:
            ran = execute([*archon_command(), "forge", op, "--json", "--data-file", data.name], cwd,
                          timeout=FORGE_SECONDS, env=tool_forge_env())
        except OSError as exc:
            raise ValueError("forge " + op + ": the archon command did not run: " + type(exc).__name__) from None
    try:
        answer = json.loads(ran["stdout"])
    except ValueError:
        answer = None
    if not isinstance(answer, dict) or not isinstance(answer.get("ok"), bool):
        raise ValueError("forge " + op + " gave no answer (exit " + str(ran["exit_code"])
                         + "); a write may or may not have happened")
    if not answer["ok"]:
        error, mutation = answer.get("error"), answer.get("mutation")
        error = error if isinstance(error, dict) else {}
        outcome = (mutation.get("outcome") if isinstance(mutation, dict) else None) or "failed"
        raise ValueError("forge " + op + " " + str(outcome) + ": " + str(error.get("kind")) + ": "
                         + str(error.get("message"))[:200])
    result = answer.get("result")
    if not isinstance(result, dict) or result.get("op") != op or "value" not in result:
        raise ValueError("forge " + op + " answered for another operation")
    if ran["exit_code"] not in (0, 2):
        raise ValueError("forge " + op + " did not end normally (exit " + str(ran["exit_code"])
                         + "); a write may or may not have happened")
    if ran["exit_code"] == 2:  # completed, but the host could not record it on the run; stderr says why
        print(ran["stderr"].strip()[:500], file=sys.stderr)
    return result["value"]


def repo_name(repo: dict[str, str]) -> str:
    return repo["host"] + "/" + repo["path"]


def same_repo(first: dict[str, str], second: dict[str, str]) -> bool:
    return repo_name(first).casefold() == repo_name(second).casefold()


def resolve_remote(cwd: Path, url: str, web: bool = False) -> dict[str, Any]:
    """What a forge plugin makes of a remote URL, or with web of a web URL. The URL stays out of every message: a
    remote URL can carry a credential."""
    found = archon_forge(cwd, "resolve", {"remote": url, **({"web": True} if web else {})})
    if not isinstance(found, dict) or found.get("kind") != "resolved" or not isinstance(found.get("repo"), dict):
        raise ValueError("A URL does not resolve to a repository through a forge plugin")
    return found


def forge_repository(cwd: Path, remote: str) -> dict[str, str]:
    """The repository of this run's forge calls, read as the engine's repository() reads it (ARCHON_RUN_REPOSITORY).
    It must be the repository the remote pushes to: a PR call must not name another one than the branch went to.
    Outside a run, and for a run without a repository, it is the remote's. Unlike the engine, which then reports no
    repository, a run URL that no plugin claims raises."""
    key = ("repository", str(cwd), remote)
    if key not in FORGE_MEMO:
        got = execute(["git", "remote", "get-url", "--push", remote], cwd)
        if got["exit_code"] != 0:
            raise ValueError("There is no remote " + remote)
        pushed = resolve_remote(cwd, got["stdout"].strip())["repo"]
        source = json.loads(os.environ.get("ARCHON_RUN_REPOSITORY") or "null")
        run = pushed if source is None else (source["repo"] if "repo" in source
                                             else resolve_remote(cwd, source["remote"])["repo"])
        if not same_repo(run, pushed):
            raise ValueError("The run's repository is " + repo_name(run) + ", but remote " + remote + " pushes to "
                             + repo_name(pushed))
        FORGE_MEMO[key] = run
    return FORGE_MEMO[key]


def gh_repo(cwd: Path, remote: str) -> list[str]:
    """gh picks its own repository among a checkout's remotes. A gh call that lists PRs or creates a label names the
    one the typed calls use."""
    return ["--repo", repo_name(forge_repository(cwd, remote))]


def pr_ref_from_url(cwd: Path, url: str) -> dict[str, Any]:
    """The typed reference of the PR at a web URL."""
    found = resolve_remote(cwd, url, web=True)
    subject = found.get("subject")
    if not isinstance(subject, dict) or subject.get("kind") != "pr":
        raise ValueError("Not a pull request URL: " + url[:200])
    return {"repo": found["repo"], "number": subject["number"]}


def token_login(cwd: Path) -> str | None:
    """The account FACTORY_GH_TOKEN belongs to, or in App mode the one of Archon's installation token (an
    installation token cannot read /user, so GraphQL's viewer answers), or None when gh cannot read it."""
    key = ("token", str(cwd))
    if key not in FORGE_MEMO:
        query = (["gh", "api", "graphql", "-f", "query=query{viewer{login}}", "--jq", ".data.viewer.login"]
                 if forge_mode() == "app" else ["gh", "api", "user", "--jq", ".login"])
        asked = forge_execute(query, cwd, timeout=60)
        login = asked["stdout"].strip()
        valid = asked["exit_code"] == 0 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}(\[bot\])?", login)
        FORGE_MEMO[key] = login if valid else None  # a failure too: preflight reports what its checks were skipped for
    return FORGE_MEMO[key]


def check_forge_actor(cwd: Path, repo: dict[str, str]) -> str:
    """The login the typed forge calls act as on repo. With FACTORY_GH_TOKEN set it must be the token's account, the
    automation account. Without it there is no account to compare with."""
    if forge_mode() == "app":
        return check_app_actor(cwd, repo)
    key = ("actor", str(cwd), repo_name(repo))
    if key not in FORGE_MEMO:
        found = archon_forge(cwd, "actor.self", {"repo": repo})
        actor = found.get("actor") if isinstance(found, dict) else None
        login = actor.get("login") if isinstance(actor, dict) else None
        if not isinstance(login, str) or not login:
            raise ValueError("The account of Archon's forge could not be read; nothing was written")
        FORGE_MEMO[key] = login
    actor_login = FORGE_MEMO[key]
    if forge_token():
        expected = token_login(cwd)
        if expected is None:
            raise ValueError("FACTORY_GH_TOKEN's login could not be read; nothing was written")
        if expected.casefold() != actor_login.casefold():
            raise ValueError("Archon's forge acts as " + actor_login + " on " + repo_name(repo)
                             + ", not as the automation account " + expected + "; nothing was written")
    return actor_login


def app_url_host() -> str | None:
    try:
        return urllib.parse.urlsplit(os.environ.get(APP_URL_ENV, "")).hostname
    except ValueError:
        return None


def app_forge_problem(repo: dict[str, str]) -> str | None:
    """Why Archon's typed forge calls would not use the helper's installation token on repo. Archon takes that path
    (selectCredential) only when the token it hands out starts with ghs_, the credential source, the App's repository
    and the App's URL are set, the URL is on github.com, and the call is on github.com for that repository."""
    if TOOL_APP:
        if repo.get("host") == FORGE_DEFAULT_HOST and repo.get("path", "").casefold() == TOOL_APP["repo"].casefold():
            return None
        return "This tool's token is for " + TOOL_APP["repo"] + ", not " + repo_name(repo)
    app_repo = os.environ.get(APP_REPO_ENV, "")
    if (not os.environ.get(CREDENTIAL_PORT_ENV) or not app_repo or not os.environ.get("GH_TOKEN", "").startswith("ghs_")
            or app_url_host() != FORGE_DEFAULT_HOST):
        return APP_PORT_HINT
    if repo.get("host") != FORGE_DEFAULT_HOST or repo.get("path", "").casefold() != app_repo.casefold():
        return "The run's repository is " + app_repo + ", not " + repo_name(repo)
    return None


def check_app_actor(cwd: Path, repo: dict[str, str]) -> str:
    """App mode: the typed calls act as the helper's installation token (Archon takes the same path), which the gate
    reads through GraphQL because actor.self needs /user. It must be <slug>[bot]."""
    expected = app_login()
    problem = app_forge_problem(repo) or (None if expected else APP_SLUG_ENV + " is not set; App mode compares the "
                                                                             "account with <slug>[bot]")
    login = None if problem else token_login(cwd)
    if not problem and login is None:
        problem = "The App's login could not be read through Archon's credential helper"
    if not problem and login.casefold() != str(expected).casefold():
        problem = "Archon's installation token acts as " + str(login) + " on " + repo_name(repo) + ", not as " + str(expected)
    if problem:
        raise ValueError(problem + "; nothing was written")
    return str(login)


def forge_call(cwd: Path, repo: dict[str, str], op: str, request: dict[str, Any]) -> Any:
    """One typed forge operation on repo, after the actor check."""
    check_forge_actor(cwd, repo)
    return archon_forge(cwd, op, request)


def set_pr_draft(cwd: Path, ref: dict[str, Any], draft: bool) -> None:
    forge_call(cwd, ref["repo"], "pr.draft" if draft else "pr.ready", {"ref": ref})


# `archon workflow resume` accepts a failed or a paused run, so a failed run is live too.
LIVE_RUN_STATUSES = ("running", "pending", "paused", "failed")
LIVE_RUN_LIMIT = 1000


def live_run_paths(cwd: Path, command: list[str] | None = None) -> set[Path]:
    """Working paths of the runs that Archon still considers live, for all projects. The CLI reports `working_path`
    per run and `total` per filter, so no gate or tool reads Archon's database. command is the Archon to ask, by
    default the one that runs this gate. An incomplete answer is an error."""
    paths: set[Path] = set()
    command = command or archon_command()
    for status in LIVE_RUN_STATUSES:
        try:
            listed = execute([*command, "workflow", "runs", "--all", "--json", "--status", status, "--limit",
                              str(LIVE_RUN_LIMIT)], cwd, timeout=120)
        except OSError as exc:
            raise ValueError("the archon command did not run: " + type(exc).__name__) from None
        if listed["exit_code"] != 0:
            raise ValueError("archon workflow runs failed with exit code " + str(listed["exit_code"]))
        try:
            data = json.loads(listed["stdout"])
            runs, total = data["runs"], data["total"]
            if not isinstance(runs, list) or type(total) is not int:
                raise TypeError
            paths.update(Path(run["working_path"]).resolve() for run in runs if run.get("working_path"))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ValueError("archon workflow runs gave an answer that cannot be read") from None
        if total != len(runs):
            raise ValueError("archon workflow runs gave %d of %d %s runs" % (len(runs), total, status))
    return paths


def archon_env_files(cwd: Path | None = None) -> list[str]:
    """Archon's environment files, which hold the factory's variables and credentials: the install's `.env` and its
    copies (`.env.*`), and the repository's `.archon/.env`, in the checkout and in the main checkout of a worktree
    (Archon reads it from the repository root). A file that does not exist is listed too."""
    cwd = cwd or Path.cwd()
    home = archon_home()
    found = [home / ".env"]
    try:
        found += sorted(p for p in home.glob(".env.*") if p.is_file())
    except OSError:
        pass
    found.append(cwd / ".archon" / ".env")
    # Not through execute: this is the gate's own query, not a command it runs for the project.
    common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd,
                            capture_output=True, text=True, encoding="utf-8", timeout=30)
    if common.returncode == 0 and common.stdout.strip():
        found.append(Path(common.stdout.strip()).parent / ".archon" / ".env")
    return list(dict.fromkeys(str(p) for p in found))


# The agents' read denials (issue #200). The Claude sandbox restricts the shell, not the Read, Grep and Glob tools. A
# permission deny rule Read(//path) blocks those tools, and with the sandbox on, Claude Code adds it to the shell's
# read denials too. Agent nodes load project settings only (settingSources: [project]); that source is the checkout's
# .claude/settings.json (settings.local.json is the "local" source, which Archon cannot select). The gate writes that
# file and a .gitignore beside it that hides both from git: they are never committed, are no change of a round and
# no change in a read-only node.
AGENT_SETTINGS = ".claude/settings.json"
AGENT_IGNORE = ".claude/.gitignore"
# The pack's plain-technical-english skill, for the agent nodes that name it (optional). Archon 0.19 searches no pack
# folder, and a node with settingSources: [project] finds skills only in the checkout's .claude/skills. So the gate
# copies the pack's frozen copy there, hides it with the same .gitignore and removes it with the settings. The mark file
# tells the gate's copy from a project's own skill of that name, which wins.
AGENT_SKILL = "plain-technical-english"
AGENT_SKILL_DIR = ".claude/skills/" + AGENT_SKILL
AGENT_SKILL_MARK = ".rcf-pack"
AGENT_SKILL_MARK_TEXT = "Copied by the rcf pack for this run; removed at finish.\n"
AGENT_IGNORE_TEXT = "/.gitignore\n/settings.json\n/skills/" + AGENT_SKILL + "/\n"
# Characters a path may have in a rule. A rule is a gitignore pattern inside Read(...): *, ?, [, ], the backslash, !
# and the parentheses are syntax there, and a space is not verified. Any other path fails closed.
RULE_PATH = re.compile(r"/[A-Za-z0-9._/@+=,:~-]*")


def oracles_root() -> Path:
    """The folder of the pinned oracle clones (oracle_checkout)."""
    return archon_home() / "radio-cps-factory" / "oracles"


def agent_denials(policy: dict[str, Any], cwd: Path) -> list[str]:
    """What no agent of a delivery run may read: the pinned oracle clones, each oracle source that is a local
    directory (as given and resolved), the signing folder and identity file, the bench job signing key, each deny-list
    file and Archon's environment files. An oracle variable that cannot be parsed fails closed."""
    paths = [str(oracles_root())]
    for entry in oracles(policy):
        if entry["source_env"] is not None:
            value = os.environ.get(entry["source_env"], "")
            source = parse_oracle_source(value)
            if source["kind"] == "path":
                paths += [str(Path(value.strip()).expanduser()), source["path"]]
    return list(dict.fromkeys([*paths, *signing_paths(), *job_key_paths(), *app_key_paths(), *deny_files(policy),
                               *archon_env_files(cwd)]))


def agent_settings(policy: dict[str, Any], cwd: Path) -> dict[str, Any]:
    """The checkout's .claude/settings.json for agent nodes: a Read deny rule for each denied path and everything below
    it, under its given and its real name, and Edit deny rules for this file, its .gitignore and the skill folder the
    gate places, so an agent cannot weaken or change them. A path that a rule cannot hold fails closed. In App mode it
    also blanks the installation token, the server's port and the App settings in the agents' environment."""
    rules: list[str] = []
    targets = [("Read", p, ("", "/**")) for p in agent_denials(policy, cwd)]
    targets += [("Edit", str(cwd / name), ("",)) for name in (AGENT_SETTINGS, AGENT_IGNORE)]
    targets.append(("Edit", str(cwd / AGENT_SKILL_DIR), ("", "/**")))
    for tool, path, suffixes in targets:
        for name in dict.fromkeys((os.path.abspath(path), os.path.realpath(path))):
            if not RULE_PATH.fullmatch(name):
                raise ValueError("A path the agents must not read cannot be written as a permission rule (it holds a "
                                 "space or a pattern character): " + name)
            rules += [tool + "(/" + name + suffix + ")" for suffix in suffixes]
    settings: dict[str, Any] = {"permissions": {"deny": list(dict.fromkeys(rules))}}
    if forge_mode() == "app":
        settings["env"] = {name: "" for name in AGENT_BLANK_ENVS}
    return settings


def agent_settings_problems(cwd: Path) -> list[str]:
    """Why the gate cannot write the agents' settings into this checkout. Empty when it can."""
    folder = cwd / ".claude"
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        return [".claude in the checkout is a symbolic link or a file; the gate writes the agents' read denials there"]
    tracked = git(cwd, "ls-files", "--", AGENT_SETTINGS, AGENT_IGNORE).split()
    if tracked:
        return ["The project tracks " + ", ".join(tracked) + "; the gate writes the agents' read denials to "
                + AGENT_SETTINGS + ". Move the project's Claude settings out of these files"]
    settings = cwd / AGENT_SETTINGS
    if (settings.exists() or settings.is_symlink()) and not agent_settings_ours(cwd):
        return ["An untracked " + AGENT_SETTINGS + " is in the checkout; remove it, the gate writes that file"]
    return []


def agent_settings_ours(cwd: Path) -> bool:
    """The gate wrote the agents' settings: its .gitignore is there, a regular file with exactly the gate's text."""
    ignore = cwd / AGENT_IGNORE
    try:
        return (not ignore.is_symlink() and ignore.is_file() and not (cwd / AGENT_SETTINGS).is_symlink()
                and ignore.read_text(encoding="utf-8") == AGENT_IGNORE_TEXT)
    except (OSError, UnicodeError):
        return False


def write_agent_settings(policy: dict[str, Any], cwd: Path, settings: dict[str, Any] | None = None) -> list[str]:
    """Write the agents' settings (agent_settings unless given) and the .gitignore that hides them, place the pack's
    skill (place_agent_skill), then prove that git sees none of it. Returns the rules. Fails closed: nothing is
    written when a problem is found, and a file that git sees is removed again and is an error."""
    problems = agent_settings_problems(cwd)
    if problems:
        raise ValueError("; ".join(problems))
    if settings is None:
        settings = agent_settings(policy, cwd)
    (cwd / ".claude").mkdir(exist_ok=True)
    for name, text in ((AGENT_IGNORE, AGENT_IGNORE_TEXT), (AGENT_SETTINGS, json.dumps(settings, indent=2) + "\n")):
        temporary = cwd / (name + ".rcf-tmp")
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, cwd / name)
    placed = place_agent_skill(cwd)
    seen = [n for n in changed(cwd)
            if n in (AGENT_SETTINGS, AGENT_IGNORE) or (placed and n.startswith(AGENT_SKILL_DIR + "/"))]
    if seen:
        remove_agent_settings(cwd)
        raise ValueError("git does not ignore the agents' settings in this checkout: " + ", ".join(seen))
    return settings["permissions"]["deny"]


def pack_skill() -> Path:
    """The pack's frozen copy of the agents' skill."""
    return pack_root() / ".shared" / "skills" / AGENT_SKILL


def agent_skill_ours(cwd: Path) -> bool:
    """The skill folder in the checkout is the gate's copy: not a link, nothing in it tracked, and its mark file holds
    the gate's text."""
    folder, mark = cwd / AGENT_SKILL_DIR, cwd / AGENT_SKILL_DIR / AGENT_SKILL_MARK
    try:
        return (not folder.is_symlink() and folder.is_dir() and not mark.is_symlink() and mark.is_file()
                and mark.read_text(encoding="utf-8") == AGENT_SKILL_MARK_TEXT
                and not git(cwd, "ls-files", "--", AGENT_SKILL_DIR))
    except (OSError, UnicodeError, ValueError):
        return False


def copy_writable(source: Path, target: Path) -> None:
    """Copy a folder from the pack so that the copy is writable. Archon 0.20 makes a run's frozen source read-only,
    and copytree would keep those modes: the gate could then not write in the copy or remove it. Files take the
    default modes; folders get the owner's write bit after copytree has copied their modes."""
    shutil.copytree(source, target, symlinks=True, copy_function=shutil.copyfile)
    for folder, _, _ in os.walk(target):
        os.chmod(folder, os.stat(folder).st_mode | 0o700)


def remove_writable(path: Path) -> None:
    """Remove a folder that may hold read-only folders, as a copy from a read-only pack source left by an earlier
    run. Links are not followed. Raises when the folder cannot be removed."""
    for folder, names, _ in os.walk(path):
        for name in [""] + names:
            entry = os.path.join(folder, name) if name else folder
            if not os.path.islink(entry):
                os.chmod(entry, os.stat(entry).st_mode | 0o700)  # before os.walk lists it
    shutil.rmtree(path)


def place_agent_skill(cwd: Path) -> bool:
    """Copy the pack's skill into the checkout's .claude/skills, for the agent nodes that name it. The nodes name it
    as optional, so a skill the gate cannot place is no error: the gate writes nothing and returns False. That is the
    case when the pack has no copy or the copy holds a link, when .claude/skills is a link or a file, or when a
    skill folder of that name is there and is not the gate's (the project's own skill wins). The gate's own copy from
    an earlier write, as on a resume, is replaced."""
    source = pack_skill()
    if not (source / "SKILL.md").is_file() or any(p.is_symlink() for p in source.rglob("*")):
        return False
    skills, folder = cwd / ".claude" / "skills", cwd / AGENT_SKILL_DIR
    if skills.is_symlink() or (skills.exists() and not skills.is_dir()):
        return False
    if folder.exists() or folder.is_symlink():
        if not agent_skill_ours(cwd):
            return False
        remove_writable(folder)
    copy_writable(source, folder)
    (folder / AGENT_SKILL_MARK).write_text(AGENT_SKILL_MARK_TEXT, encoding="utf-8")
    return True


def unprojected_agent_nodes(text: str) -> list[str]:
    """The agent nodes of a workflow file (a node with `command:` or `prompt:`) that do not set `settingSources:
    [project]`. Archon takes a node's settingSources before the install's or the project's configuration, and loads
    the user's Claude settings (project and user) when neither sets it. Reads the file line by line: a node starts at
    `- id:`, and only its own keys count, not those of a nested block. A file without an agent node is refused."""
    nodes: list[dict[str, Any]] = []
    for line in text.splitlines():
        start = re.match(r"( *)- id: *([A-Za-z0-9_.-]+) *$", line)
        if start:
            nodes.append({"id": start[2], "indent": len(start[1]) + 2, "keys": {}})
            continue
        key = re.match(r"( *)([A-Za-z_]+):(.*)$", line)
        if nodes and key and len(key[1]) == nodes[-1]["indent"]:
            nodes[-1]["keys"][key[2]] = key[3].split(" #")[0].strip()
    agents = [n for n in nodes if "command" in n["keys"] or "prompt" in n["keys"]]
    if not agents:
        raise ValueError("The workflow file has no agent node; it cannot be checked")
    return [n["id"] for n in agents if n["keys"].get("settingSources") != "[project]"]


def user_settings_problems() -> list[str]:
    """Preflight refuses a delivery workflow whose agent nodes could load the user's Claude settings (issue #200)."""
    path = pack_root() / "rcf-deliver" / "rcf-deliver.yaml"
    try:
        missing = unprojected_agent_nodes(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return ["Cannot check which Claude settings the agents load: " + str(exc)]
    if not missing:
        return []
    return ["Agent nodes " + ", ".join(missing) + " do not set settingSources: [project], so Archon would load the "
            "user's Claude settings into delivery agents and the read denials could be overridden. Run the pack as "
            "released"]


def remove_agent_settings(cwd: Path) -> list[str]:
    """Remove the agents' settings and the skill copy that the gate wrote; anything else in .claude stays. Returns the
    removed paths."""
    if not agent_settings_ours(cwd):
        return []
    removed = []
    if agent_skill_ours(cwd):
        remove_writable(cwd / AGENT_SKILL_DIR)
        removed.append(AGENT_SKILL_DIR)
        with contextlib.suppress(OSError):
            (cwd / ".claude" / "skills").rmdir()  # only when nothing else is in it
    for name in (AGENT_SETTINGS, AGENT_IGNORE):
        if (cwd / name).exists() or (cwd / name).is_symlink():
            (cwd / name).unlink()
            removed.append(name)
    return removed


def desk_ids(policy: dict[str, Any]) -> list[str]:
    return [e["id"] for e in oracles(policy) if e["source_env"] is not None]


# ---------------------------------------------------------------- state

NOTICES_KEPT = 50  # keys of sent notices kept in the run state, so a resume does not repeat them


class NativeState:
    """Authoritative run state in Archon's revision-checked state documents (64 KiB each)."""
    def __init__(self, cwd: Path, order_id: str):
        self.command = archon_command()
        self.cwd, self.key = cwd, STATE_PREFIX + order_id

    ATTEMPTS = 3  # a call that times out on a loaded machine is tried again, with a growing pause
    BACKOFF = 2  # seconds, times the number of attempts made so far
    GET_TIMEOUT = 300  # seconds of one read
    PUT_TIMEOUT = 30  # seconds of one write

    def get(self) -> tuple[int, dict[str, Any]]:
        for attempt in range(self.ATTEMPTS):
            if attempt:
                time.sleep(self.BACKOFF * attempt)
            result = execute([*self.command, "state", "get", self.key, "--json"], self.cwd, timeout=self.GET_TIMEOUT)
            if not result["timed_out"]:
                break
        else:
            raise ValueError("State read timed out")
        if result["exit_code"] != 0:
            raise ValueError("State read failed: " + result["stderr"][:300])
        doc = json.loads(result["stdout"])
        return doc["revision"], doc.get("value") or {}

    def put(self, revision: int, value: dict[str, Any]) -> None:
        """Write value over `revision`. A write that times out may still have landed, so before the next attempt the
        document is read: it must still be at `revision` (try again) or at the next one holding exactly value (done);
        anything else is another writer's, and fails."""
        data = json.dumps(value)
        if len(data) > 60000:
            raise ValueError("Run state exceeds the state document limit; large data belongs in artifacts")
        for attempt in range(self.ATTEMPTS):
            if attempt:
                time.sleep(self.BACKOFF * attempt)
            try:
                result = subprocess.run([*self.command, "state", "put", self.key, "--if-revision", str(revision), "--json"],
                    cwd=self.cwd, input=data, text=True, encoding="utf-8", capture_output=True, timeout=self.PUT_TIMEOUT)
            except subprocess.TimeoutExpired:
                current, held = self.get()
                if current == revision:
                    continue
                if current == revision + 1 and held == json.loads(data):
                    return
                raise ValueError("State update timed out and the document changed meanwhile")
            if result.returncode != 0:
                raise ValueError("State update failed: " + result.stderr[:300])
            return
        raise ValueError("State update timed out")


BASELINE_KEY = "rcf/baseline"  # the project's state document of baselines that passed
BASELINE_KEPT = 40  # passes kept in that document, the newest ones


def baseline_store(cwd: Path) -> NativeState:
    store = NativeState(cwd, "baseline")
    store.key = BASELINE_KEY
    return store


RUN_BRANCH_PREFIX = "archon/task-rcf-deliver-"


def take_run_branch(cwd: Path, run_id: str, prefix: str = RUN_BRANCH_PREFIX,
                    continues: Callable[[], Any] | None = None) -> None:
    """Put the checkout on the run's branch, at HEAD. Archon names a label or CLI run's branch with the workflow's
    prefix, but cuts `archon/task-web-worker-<n>` for a run started through the serve API; publish, the ready rule and
    the refresh know a run by the prefix (issue #446). continues, asked only without the prefix, says that the run
    updates the open PR of the branch it is on: it stays there. The branch that Archon cut stays as it is: Archon
    removes it with the worktree. A name that is taken stops the run; it can hold another run's work."""
    if git(cwd, "rev-parse", "--abbrev-ref", "HEAD").startswith(prefix) or (continues and continues()):
        return
    name = prefix + run_id[:8]
    made = execute(["git", "switch", "-q", "--no-track", "-c", name], cwd)
    if made["exit_code"] != 0:
        raise ValueError("The run's branch " + name + " could not be created: " + made["stderr"].strip()[:200])


CONFLICT_LABEL = "factory:conflict"  # the refresh sets it; a person removes it (issue #290)
PR_FIELDS = ("number,url,headRefName,headRefOid,baseRefName,isDraft,isCrossRepository,mergeable,mergeStateStatus,"
             "statusCheckRollup,labels")
CHECK_PASSED = frozenset(("SUCCESS", "SKIPPED", "NEUTRAL"))
CHECK_FAILED = frozenset(("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"))
CHECK_RUNNING = frozenset(("QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED", "EXPECTED"))


def check_outcome(entry: Any) -> tuple[str, str]:
    """(name, passed|failed|unfinished|unreadable) of one entry of a PR's statusCheckRollup: a check run has status and
    conclusion, a commit status has state. A value that is not known is unreadable, never passed."""
    if not isinstance(entry, dict):
        return "?", "unreadable"
    name = entry.get("name") or entry.get("context")
    name = name if isinstance(name, str) and name else "?"
    if "status" in entry:
        status = str(entry.get("status") or "").upper()
        if status in CHECK_RUNNING:
            return name, "unfinished"
        value = str(entry.get("conclusion") or "").upper() if status == "COMPLETED" else ""
    else:
        value = str(entry.get("state") or "").upper()
        if value in CHECK_RUNNING:
            return name, "unfinished"
    if value in CHECK_PASSED:
        return name, "passed"
    return name, "failed" if value in CHECK_FAILED else "unreadable"


def github_mergeable(pr: dict[str, Any]) -> str:
    """GitHub's answer on whether a PR merges into its base, from `mergeable` and `mergeStateStatus`: "conflict",
    "mergeable", "mergeable-unknown" (GitHub computes it later: not yet, never yes) or "unreadable-mergeable". Merge
    drivers from `.gitattributes` do not count in GitHub's answer, so a merge that is clean in git can be a conflict
    here (issue #402)."""
    mergeable, merge_state = str(pr.get("mergeable") or "").upper(), str(pr.get("mergeStateStatus") or "").upper()
    if mergeable == "CONFLICTING" or merge_state == "DIRTY":
        return "conflict"
    if mergeable == "UNKNOWN" or merge_state == "UNKNOWN":
        return "mergeable-unknown"
    return "mergeable" if mergeable == "MERGEABLE" else "unreadable-mergeable"


def pr_ready(pr: Any, target_branch: str, expected_head: str | None = None, require_checks: bool = True,
             branch_prefix: str = RUN_BRANCH_PREFIX) -> dict[str, Any]:
    """The one rule that marks a PR ready for review (issue #203). A PR is ready only when its base is the target
    branch, its head branch starts with branch_prefix (a delivery run branch by default; rcf-analyze passes its own)
    and it is not from a fork, it does not carry CONFLICT_LABEL, its head is the commit
    the caller expects (without one, the head that this same read shows), GitHub reports no conflict with the base, and
    every check of that head has finished without failure, with at least one check. require_checks=False (policy
    ci_checks: false) skips the last point only. `pr` is the JSON of `gh pr view --json` with PR_FIELDS. Anything that
    cannot be read keeps the draft. Returns {ready, state, reasons, failed, unfinished}: state is GREEN, RED (a check
    failed, a conflict or the label: waiting does not help), PENDING (waiting may help), UNREADABLE or SKIPPED (this PR
    is not for the pack to mark); reasons are codes; failed and unfinished name checks."""
    out: dict[str, Any] = {"ready": False, "state": "UNREADABLE", "reasons": [], "failed": [], "unfinished": []}
    if not isinstance(pr, dict):
        out["reasons"] = ["unreadable"]
        return out
    skipped, red, unreadable, pending = [], [], [], []
    head = pr.get("headRefOid")
    if not isinstance(head, str) or not head:
        unreadable.append("unreadable-head")
    elif expected_head is not None and head != expected_head:
        skipped.append("head-changed")
    if not isinstance(pr.get("baseRefName"), str) or not isinstance(pr.get("headRefName"), str):
        unreadable.append("unreadable-branches")
    else:
        if pr["baseRefName"] != target_branch:
            skipped.append("wrong-base")
        if not pr["headRefName"].startswith(branch_prefix):
            skipped.append("not-run-branch")
    if pr.get("isCrossRepository") is True:
        skipped.append("fork")
    elif pr.get("isCrossRepository") is not False:
        unreadable.append("unreadable-fork")
    merge = github_mergeable(pr)
    if merge != "mergeable":
        {"conflict": red, "mergeable-unknown": pending}.get(merge, unreadable).append(merge)
    labels = pr.get("labels")
    if not isinstance(labels, list) or not all(isinstance(label, dict) for label in labels):
        unreadable.append("unreadable-labels")
    elif any(label.get("name") == CONFLICT_LABEL for label in labels):
        red.append("conflict-label")
    if require_checks:
        rollup = pr.get("statusCheckRollup")
        if not isinstance(rollup, list):
            unreadable.append("unreadable-checks")
        else:
            seen: dict[str, list[str]] = {"failed": [], "unfinished": [], "unreadable": []}
            for entry in rollup:
                name, outcome = check_outcome(entry)
                if outcome in seen:
                    seen[outcome].append(name)
            out["failed"], out["unfinished"] = seen["failed"], seen["unfinished"]
            if seen["failed"]:
                red.append("checks-failed")
            if seen["unreadable"]:
                unreadable.append("unreadable-checks")
            if seen["unfinished"]:
                pending.append("checks-pending")
            if not rollup:
                pending.append("checks-none")
    out["reasons"] = skipped + red + unreadable + pending
    out["state"] = ("SKIPPED" if skipped else "RED" if red else "UNREADABLE" if unreadable else "PENDING" if pending
                    else "GREEN")
    out["ready"] = out["state"] == "GREEN"
    return out


# Every reason code pr_ready can give: the outbound notices of rcf-analyze admit only these.
READY_REASONS = ("unreadable", "unreadable-head", "head-changed", "unreadable-branches", "wrong-base", "not-run-branch",
                 "fork", "unreadable-fork", "conflict", "mergeable-unknown", "unreadable-mergeable", "unreadable-labels",
                 "conflict-label", "unreadable-checks", "checks-failed", "checks-pending", "checks-none")


def settle_pr_ready(cwd: Path, url: str, target_branch: str, expected_head: str, require_checks: bool, wait: int,
                    clock: Callable[[], float], sleep: Callable[[float], None],
                    branch_prefix: str = RUN_BRANCH_PREFIX) -> dict[str, Any]:
    """Wait for pr_ready's answer on the PR at url (wait_for_ready, up to `wait` seconds of clock), then make its
    draft state follow it (issue #203). A green PR is marked ready; any other answer but SKIPPED puts a ready PR back
    to draft. Returns {verdict, current, draft, draft_error}:
    current is the last read (None when it failed), draft is the PR's draft state after this call (None when it was
    not read or the verdict is SKIPPED), draft_error the forge's refusal of the change ("" when none)."""
    current, verdict = wait_for_ready(cwd, {url: expected_head}, target_branch, require_checks, wait, clock, sleep,
                                      branch_prefix)[url]
    out: dict[str, Any] = {"verdict": verdict, "current": current, "draft": None, "draft_error": ""}
    if current is not None and verdict["state"] != "SKIPPED":
        is_draft = current.get("isDraft")
        out["draft"] = is_draft is not False
        if (verdict["ready"] and out["draft"]) or (not verdict["ready"] and is_draft is False):
            try:
                set_pr_draft(cwd, pr_ref_from_url(cwd, url), not verdict["ready"])
                out["draft"] = not verdict["ready"]
            except ValueError as exc:
                out["draft_error"] = str(exc)[:300]  # unchanged
    return out


def check_names(items: list[str]) -> list[str]:
    """The check names that a run records: the first CI_NAMES_SHOWN, printable, at most CI_NAME_LENGTH long."""
    return ["".join(c for c in n if c.isprintable())[:CI_NAME_LENGTH] for n in items[:CI_NAMES_SHOWN]]


def read_pr(cwd: Path, ref: str, fields: str = PR_FIELDS) -> tuple[dict[str, Any] | None, str]:
    """One read of a PR, by default with everything pr_ready needs: its head and its checks come from the same call."""
    viewed = forge_execute(["gh", "pr", "view", ref, "--json", fields], cwd, timeout=120)
    try:
        pr = json.loads(viewed["stdout"]) if viewed["exit_code"] == 0 else None
    except ValueError:
        pr = None
    return (pr, "") if isinstance(pr, dict) else (None, viewed["stderr"].strip()[:200] or "no readable answer")


def wait_for_ready(cwd: Path, heads: dict[str, str], target_branch: str, require_checks: bool, wait: float,
                   clock: Callable[[], float], sleep: Callable[[float], None], branch_prefix: str = RUN_BRANCH_PREFIX
                   ) -> dict[str, tuple[dict[str, Any] | None, dict[str, Any]]]:
    """Wait for the checks of PRs that were just pushed (issues #203, #423). heads maps each PR url to the commit its
    head must be. It reads every PR that has not settled every CI_POLL_SECONDS, all under one deadline of `wait`
    seconds; 0 reads once. A PR settles when pr_ready calls it green, red (a check failed, a conflict or
    CONFLICT_LABEL) or not the pack's to mark. Returns {url: (the last read, its verdict)}. Never raises."""
    deadline, results = clock() + wait, {}
    while True:
        for url, head in heads.items():
            if url not in results or results[url][1]["state"] not in ("GREEN", "RED", "SKIPPED"):
                current, _ = read_pr(cwd, url)
                results[url] = (current, pr_ready(current, target_branch, head, require_checks, branch_prefix))
        left = deadline - clock()
        if left <= 0 or all(verdict["state"] in ("GREEN", "RED", "SKIPPED") for _, verdict in results.values()):
            return results
        sleep(min(CI_POLL_SECONDS, left))


def ready_green_prs(cwd: Path, remote: str, target_branch: str, apply: bool = True,
                    require_checks: bool = True) -> dict[str, Any]:
    """Mark ready every open factory draft that goes to the target branch and passes pr_ready (issues #169, #203):
    a stacked PR whose parent was merged, and a PR whose checks finished after the run that opened it. Any other
    draft stays a draft; `waiting` says why. This never raises: a PR that cannot be read or changed stays a draft,
    and the returned errors say why."""
    found: dict[str, Any] = {"candidates": [], "ready": [], "waiting": [], "errors": []}
    try:
        repo = gh_repo(cwd, remote)
    except ValueError as exc:
        found["errors"].append("Open draft PRs could not be listed: " + str(exc)[:200])
        return found
    listed = forge_execute(["gh", "pr", "list", "--state", "open", "--draft", "--base", target_branch, "--limit", "100",
                      "--json", "number,url,headRefName,baseRefName,isDraft,isCrossRepository", *repo], cwd, timeout=120)
    try:
        prs = json.loads(listed["stdout"]) if listed["exit_code"] == 0 else None
    except ValueError:
        prs = None
    if not isinstance(prs, list):
        found["errors"].append("Open draft PRs could not be listed: " + listed["stderr"].strip()[:200])
        return found
    for pr in prs:
        if not (isinstance(pr, dict) and pr.get("isDraft") is True and pr.get("isCrossRepository") is False
                and str(pr.get("headRefName", "")).startswith(RUN_BRANCH_PREFIX)
                and pr.get("baseRefName") == target_branch and isinstance(pr.get("number"), int)):
            continue
        url = str(pr.get("url"))
        current, problem = read_pr(cwd, url)
        if current is None:
            found["errors"].append("PR #" + str(pr["number"]) + " could not be read: " + problem)
            continue
        verdict = pr_ready(current, target_branch, None, require_checks)
        if not verdict["ready"]:
            found["waiting"].append({"pr": url, "state": verdict["state"], "reasons": verdict["reasons"],
                                     "failed": verdict["failed"][:CI_NAMES_SHOWN],
                                     "unfinished": verdict["unfinished"][:CI_NAMES_SHOWN]})
            continue
        found["candidates"].append(url)
        if not apply:
            continue
        try:
            set_pr_draft(cwd, pr_ref_from_url(cwd, url), False)
            found["ready"].append(url)
        except ValueError as exc:
            found["errors"].append("PR #" + str(pr.get("number")) + " could not be marked ready: " + str(exc)[:200])
    return found


def merge_queue(cwd: Path, remote: str, branch: str) -> bool | None:
    """Whether a ruleset puts the branch behind a GitHub merge queue (issue #191), or None when the rules cannot be
    read. The queue tests each PR on top of the branch and the PRs ahead of it, so a PR that is only behind needs no
    merge of the target."""
    try:
        repo = forge_repository(cwd, remote)
    except ValueError:
        return None
    read = forge_execute(["gh", "api", "repos/" + repo["path"] + "/rules/branches/" + urllib.parse.quote(branch, safe=""),
                    "--hostname", repo["host"], "--paginate"], cwd, timeout=120)
    try:
        rules = json.loads(read["stdout"]) if read["exit_code"] == 0 else None
    except ValueError:
        rules = None
    if not isinstance(rules, list):
        return None
    return any(isinstance(r, dict) and r.get("type") == "merge_queue" for r in rules)


def checkout_target(cwd: Path) -> tuple[dict[str, Any], str, str]:
    """The checkout's copy of the policy, and the target remote and branch it names. It decides nothing else."""
    try:
        checkout, _ = load_policy(checkout_reader(cwd))
    except (OSError, ValueError):
        checkout = {}
    remote, branch = str(checkout.get("target_remote", "origin")), str(checkout.get("target_branch", "main"))
    for value in (remote, branch):
        if not re.fullmatch(r"[A-Za-z0-9._/-]+", value) or ".." in value:
            raise ValueError("Invalid target_remote or target_branch")
    return checkout, remote, branch


def fetched_target(cwd: Path, fetch: Callable[[str, str, str], dict[str, Any]]) -> tuple[dict[str, Any], str, str, str]:
    """The checkout's copy of the policy, and the name, ref and commit of the target branch it names. With the remote,
    fetch(remote, branch, ref) fetches the branch into refs/remotes/<remote>/<branch>; without it the local branch
    counts. A failed fetch or a missing branch raises ValueError."""
    checkout, remote, branch = checkout_target(cwd)
    if execute(["git", "remote", "get-url", remote], cwd)["exit_code"] == 0:
        ref = "refs/remotes/" + remote + "/" + branch
        fetched = fetch(remote, branch, ref)
        if fetched["exit_code"] != 0:
            raise ValueError("Fetching " + branch + " from " + remote + " failed: " + fetched["stderr"].strip()[:200])
    else:
        ref = "refs/heads/" + branch
    commit = execute(["git", "rev-parse", "--verify", "--quiet", ref + "^{commit}"], cwd)
    if commit["exit_code"] != 0:
        raise ValueError("The target branch " + branch + " does not exist")
    return checkout, branch, ref, commit["stdout"].strip()


def unsigned_commits(cwd: Path, allowed_signers: str, fingerprint: str, *revisions: str) -> list[str]:
    """The commits of the revisions, merge commits included, without a good signature of the key with this
    fingerprint. Names and addresses prove nothing."""
    log = git(cwd, "-c", "gpg.ssh.allowedSignersFile=" + allowed_signers, "log", "--format=%H %G? %GK", *revisions)
    return [line.split()[0] for line in log.splitlines() if line.split()[1:] != ["G", fingerprint]]


# ---------------------------------------------------------------- gates

class Gates:
    def __init__(self, cwd: Path | None = None, artifacts: Path | None = None, order_id: str | None = None,
                 state: Any = None, baselines: Any = None, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.cwd = Path(git(cwd or Path.cwd(), "rev-parse", "--show-toplevel")).resolve()
        self.artifacts = (artifacts or Path(os.environ["ARTIFACTS_DIR"])).resolve()
        if self.artifacts == self.cwd or self.cwd in self.artifacts.parents:
            raise ValueError("Run artifacts must live outside the checkout")
        self.artifacts.mkdir(parents=True, exist_ok=True)
        self.order_id = order_id or os.environ["WORKFLOW_ID"]
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", self.order_id):
            raise ValueError("Invalid workflow ID")
        self.state = state or NativeState(self.cwd, self.order_id)
        # The project's record of baselines that passed (see baseline()). Tests give a stand-in.
        self.baselines = baselines or baseline_store(self.cwd)
        # The ci gate waits between reads of a PR's checks. Tests give a clock that sleep moves, so nothing really waits.
        self.sleep, self.clock = sleep, clock
        # Values read once per gate action (one action is one process): see gate_action() and cached().
        self._cache: dict[str, Any] = {}
        self._depth = 0
        # The head of a stack parent that the forge reported merged (merged_stack_parent). The own-commit gates
        # exclude it: after a squash or rebase merge the parent's commits are not in the target branch. Every state
        # write keeps it (put_state), so a later action that cannot read the forge judges the candidate the same way.
        self.parent_head: str | None = None

    def cached(self, key: str, read: Callable[[], Any]) -> Any:
        """read() once per gate action. Outside an action (a direct call) it reads every time. Never across actions."""
        if self._depth == 0:
            return read()
        if key not in self._cache:
            self._cache[key] = read()
        return self._cache[key]

    def put_state(self, revision: int, value: dict[str, Any]) -> None:
        """Write the run state. The values this action keeps from the state follow the written value. Every revision
        still comes from a fresh state.get(): the state document itself is never kept."""
        if self.parent_head:
            value = {**value, "merged_parent_head": self.parent_head}
        try:
            self.state.put(revision, value)
        except BaseException:
            for key in ("context", "approved_digest", "round_base"):
                self._cache.pop(key, None)
            raise
        if self._depth:  # a copy: the caller may change its value after the write
            kept = copy.deepcopy(value)
            self._cache.update(context=kept.get("context"), approved_digest=kept.get("approved_spec_digest"),
                               round_base=self.base_of(kept))

    # -- storage
    def save(self, name: str, value: Any) -> Path:
        path = self.artifacts / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return path

    def read(self, name: str) -> Any:
        return json.loads((self.artifacts / name).read_text(encoding="utf-8"))

    def update(self, **fields: Any) -> dict[str, Any]:
        revision, value = self.state.get()
        value.update(fields)
        self.put_state(revision, value)
        return value

    def notice(self, key: str, text: str, **labels: Any) -> None:
        """One Archon notice for the operator (`archon workflow attention --notices`), at most once per key, so a
        resumed node does not repeat it. Status words, counts and the PR link only: never oracle content or file
        contents. Only native state sends them (it knows the Archon command). A notice is a convenience: failing to
        send one never fails the gate."""
        command = getattr(self.state, "command", None)
        if not command:
            return
        try:
            revision, state = self.state.get()
            sent = state.get("notices") or []
            if key in sent:
                return
            argv = [*command, "workflow", "notice", text]
            for name, value in labels.items():
                if value is not None:
                    argv += ["--label", name + "=" + str(value)]
            if execute(argv, self.cwd, timeout=30)["exit_code"] == 0:
                state["notices"] = (sent + [key])[-NOTICES_KEPT:]
                self.put_state(revision, state)
        except Exception:  # noqa: BLE001 - see the docstring
            pass

    def context(self) -> dict[str, Any]:
        # Only init writes the context (and the policy in it), and the request gate its seed from an issue: an action
        # reads it from the state once.
        context = self.cached("context", lambda: self.state.get()[1].get("context"))
        if not isinstance(context, dict):
            self._cache.pop("context", None)
            raise ValueError("Run is not initialized")
        return context

    def policy(self) -> dict[str, Any]:
        return self.context()["policy"]

    def approved(self) -> dict[str, Any]:
        """The approved specification. approved-spec.json is read on every call and must match approved_spec_digest.
        The digest is kept for the action and follows every state write (put_state); a file that does not match it
        is compared with a fresh read of the state, and a mismatch there raises, every time."""
        spec = self.read("approved-spec.json")
        digest = sha(spec)
        if self._depth == 0 or digest != self._cache.get("approved_digest"):
            self._cache.pop("approved_digest", None)
            if digest != self.cached("approved_digest", lambda: self.state.get()[1].get("approved_spec_digest")):
                raise ValueError("Approved specification changed or was never approved")
        return spec

    def head(self) -> str:
        return git(self.cwd, "rev-parse", "HEAD")

    def fetch_branch(self, remote: str, branch: str, ref: str, timeout: int = 300, check: bool = False) -> dict[str, Any]:
        """Fetch one branch of the remote into ref. check=True raises as git() does. Within one gate action a fetch
        that succeeded is not repeated: no step of an action changes the remote's branches between two fetches of
        the same branch (publish pushes only the run's own branch, after its last fetch). A wait, such as the radio
        session, is a node of its own, so the next action fetches again. A failed fetch is tried again."""
        key = "fetch " + "\0".join((remote, branch, ref))
        fetched = self._cache.get(key) if self._depth else None
        if fetched is None:
            fetched = forge_execute(["git", "fetch", "--no-tags", remote, "+refs/heads/" + branch + ":" + ref], self.cwd, timeout)
            if fetched["exit_code"] == 0 and self._depth:
                self._cache[key] = fetched
        if check and fetched["exit_code"] != 0:
            raise ValueError("git fetch failed: " + fetched["stderr"].strip()[:500])
        return fetched

    def terms(self) -> list[str]:
        return leakguard.deny_terms(deny_envs(self.policy()))

    def allow(self) -> list[str]:
        """Policy leak_allow: callsign-shaped tokens that owner text and outbound text may hold."""
        return list(self.policy().get("leak_allow") or [])

    def literals(self) -> list[str]:
        """Policy leak_allow_literals: exact strings (a repository URL, say) that every scan except the oracle
        answers' masks, also when they hold a deny term."""
        return list(self.policy().get("leak_allow_literals") or [])

    def run(self, item: dict[str, Any], cwd: Path | None = None) -> dict[str, Any]:
        safe_argv(item["argv"])
        limits = check_limits(self.policy())
        result = execute(item["argv"], cwd or self.cwd, item.get("timeout_seconds", 300), env=limits["env"],
                         isolate=not self.policy().get("allow_device_access", False),
                         secrets=secrets_for(self.policy()), nice=limits["nice"])
        return {"id": item["id"], **result}

    def run_check(self, data: dict[str, Any]) -> dict[str, Any]:
        """Run one of the policy's `checks` for an implementer, on the checkout as it is now, under the gate's sandbox:
        no device access, no factory secrets. The agents' sandbox cannot run some project tools, for example a package
        manager that locks a fixed folder outside the checkout (issue #124). Only `checks`: never an oracle check, a
        generate or a radio command. The result only informs the agent; the checkpoint runs every check again."""
        checks = {c["id"]: c for c in self.policy()["checks"]}
        check_id = str(data.get("id") or "")
        if check_id not in checks:
            raise ValueError("Unknown check " + json.dumps(check_id[:100]) + "; the policy's checks are " + ", ".join(checks))
        _, state = self.state.get()
        before = set(changed(self.cwd))
        result = self.run(checks[check_id])
        cleaned = self.remove_check_output(before)
        folder = self.artifacts / "rounds" / str(state.get("round", 0)) / "agent-checks"
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / (check_id + "-" + str(len(list(folder.glob(check_id + "-*.log"))) + 1) + ".log")
        output = result["stdout"] + "\n" + result["stderr"]
        write_command_log(log, result["argv"], result["stdout"], result["stderr"])
        return {"id": check_id, "exit_code": result["exit_code"], "timed_out": result["timed_out"],
                "digest": digest_lines(output) if result["exit_code"] else [], "tail": tail(output, 4000), "log": str(log),
                "cleaned": cleaned[:50]}

    def trailer_problem(self, key: str, value: Any, rules: dict[str, str | None]) -> str | None:
        """Why a trailer cannot go into a commit message, or None. The message leaves the machine: one line of printable
        text within the length limit, the policy's pattern for the key, and the outbound leak filter. The reason names
        the key and reason codes, never the value."""
        if key not in rules:
            return key + ": not a trailer key of the policy (" + (", ".join(rules) or "none") + ")"
        if not isinstance(value, str) or not value.strip() or len(value) > TRAILER_VALUE_MAX or not value.isprintable():
            return key + ": the value must be one line of printable text, 1 to " + str(TRAILER_VALUE_MAX) + " characters"
        if rules[key] is not None and not re.fullmatch(rules[key], value.strip()):
            return key + ": the value does not match the policy's pattern " + rules[key]
        found = leakguard.scan_outbound({key: value}, self.terms(), self.allow(), self.literals())
        if found:
            return key + ": fails the outbound leak filter (" + "/".join(found[0]["reasons"]) + ")"
        return None

    def commit_trailers(self, reports: list[dict[str, Any]], policy: dict[str, Any],
                        spec: dict[str, Any] | None = None) -> tuple[list[str], list[str]]:
        """The trailers of this round's commit. First those of the approved specification (issue #187): the owner saw
        them, and spec-check validated them. Then those the implementers ask for (issue #188), for keys the
        specification does not set. Returns the trailer lines and, for each refused one, why (never the value)."""
        rules = trailer_rules(policy)
        lines, refused, seen = [], [], set()
        for item in [t for t in (spec or {}).get("trailers") or [] if isinstance(t, dict)]:
            key, value = str(item.get("key", ""))[:40], item.get("value")
            problem = self.trailer_problem(key, value, rules)  # the policy may have changed since the approval
            if problem:
                refused.append("specification trailer " + problem)
            else:
                lines.append(key + ": " + value.strip())
            seen.add(key)
        from_spec = set(seen)
        for item in [t for r in reports for t in (r.get("commit_trailers") or []) if isinstance(t, dict)][:TRAILERS_MAX]:
            key, value = str(item.get("key", ""))[:40], item.get("value")
            if key in from_spec:
                refused.append(key + ": the approved specification sets this trailer")
                continue
            if key in seen:
                refused.append(key + ": given twice; the first value counts")
                continue
            problem = self.trailer_problem(key, value, rules)
            if problem:
                refused.append(problem)
                if key not in rules or "leak filter" in problem:
                    seen.add(key)
            else:
                lines.append(key + ": " + value.strip())
                seen.add(key)
        return lines, refused

    def remove_check_output(self, before: set[str]) -> list[str]:
        """Undo what a check left in the checkout (issue #184): a tracked file it changed goes back to HEAD, a file
        it created goes. Otherwise the next commit takes a report or a failure screenshot that the project does not
        ignore, and the scope check counts it against the implementer. Ignored files stay (build output, caches).
        A file that was already changed before the check stays as it is. Returns the paths, relative."""
        cleaned = [n for n in changed(self.cwd) if n not in before]
        for name in cleaned:
            self.restore(name)
        return cleaned

    # -- preflight and init
    def preflight(self, data: dict[str, Any]) -> dict[str, Any]:
        problems: list[str] = []
        version = execute([*NativeState(self.cwd, "x").command, "--version"], self.cwd)
        if version["exit_code"] != 0 or not archon_supported(version["stdout"]):
            problems.append(ARCHON_REQUIRED)
        # The scope check of a merge round runs `git merge-tree --write-tree` (git 2.38), and every merge of the target
        # reads the target's .gitattributes with `git --attr-source` (git 2.40).
        found = re.search(r"(\d+)\.(\d+)", execute(["git", "--version"], self.cwd)["stdout"])
        if not found or (int(found[1]), int(found[2])) < (2, 40):
            problems.append("git 2.40 or newer is required")
        policy: dict[str, Any] = {}
        source: dict[str, Any] = {}
        ready_drafts: dict[str, Any] | None = None
        forge_actor = None
        if forge_mode_problem():
            problems.append(str(forge_mode_problem()))
            self.save("preflight.json", {"schema_version": 1, "ready": False, "problems": problems, "checked_at": now()})
            raise ValueError("Preflight failed: " + "; ".join(problems))
        try:
            policy, source = self.target_policy()
        except (OSError, ValueError) as exc:
            problems.append("Project policy: " + str(exc))
        if changed(self.cwd):
            problems.append("The run checkout has uncommitted changes")
        identity = None
        try:
            identity = self.identity()
            self.prove_signing()
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            problems.append("Signing identity: " + str(exc))
        if policy:
            try:
                # Without a readable identity the problem is already reported; there is no folder to hide yet.
                isolation_prefix(policy.get("allow_device_access", False), None, secrets_for(policy).paths if identity else ())
            except ValueError as exc:
                problems.append(str(exc))
            try:
                leakguard.deny_terms(deny_envs(policy))
            except ValueError as exc:
                problems.append(str(exc))
            try:
                spec_paths(self.cwd, policy)
            except ValueError as exc:
                problems.append("Specification: " + str(exc))
            sources_ok = True
            for entry in oracles(policy):
                if entry["source_env"] is not None:
                    try:
                        parse_oracle_source(os.environ.get(entry["source_env"], ""))
                    except ValueError as exc:
                        sources_ok = False
                        problems.append("Oracle " + entry["id"] + " variable " + entry["source_env"] + ": " + str(exc))
                if entry["runner_env"] is not None and any(ORACLE_RUNNER in c["argv"] for c in entry["checks"]):
                    try:
                        oracle_runner(entry)
                    except ValueError as exc:
                        problems.append("Oracle " + entry["id"] + " " + str(exc))
            if policy.get("publication", "pull-request") == "pull-request":
                if forge_execute(["gh", "auth", "status"], self.cwd)["exit_code"] != 0:
                    problems.append("gh is not logged in; publication pull-request needs it")
                # An unreadable token login is reported by forge_account() below, once.
                elif forge_mode() == "none" or (forge_mode() in ("token", "app") and token_login(self.cwd) is not None):
                    try:
                        repo = forge_repository(self.cwd, policy.get("target_remote", "origin"))
                        forge_actor = check_forge_actor(self.cwd, repo)
                    except ValueError as exc:
                        problems.append("Forge: " + str(exc))
                    else:
                        # A draft that passes the ready rule (issue #203) leaves draft state: a stacked PR whose parent
                        # was merged since the last run (issue #169), or a PR whose checks finished after its run.
                        ready_drafts = ready_green_prs(self.cwd, policy.get("target_remote", "origin"),
                                                       policy.get("target_branch", "main"),
                                                       require_checks=policy.get("ci_checks", True))
            for tool in policy.get("required_tools", []):
                if not shutil.which(tool):
                    problems.append("Required tool missing: " + tool)
            # Radio port variables are checked by the specification gate, only for the radios the order uses.
            # A radio on the bench host whose host variable is set: the host answers and can isolate its port. Unset
            # bench variables are reported like port variables, for the orders that use the radio.
            problems += bench_radio_problems(policy)
            if identity and sources_ok:  # otherwise that problem is reported already
                try:
                    agent_settings(policy, self.cwd)
                except ValueError as exc:
                    problems.append("Agent read denials: " + str(exc))
        problems += agent_settings_problems(self.cwd) + user_settings_problems()
        forge_login = None
        if forge_mode() in ("token", "app"):
            forge_login, forge_problems = self.forge_account(policy)
            problems += forge_problems
        problems += self.capacity(policy)
        ready = not problems
        result = {"schema_version": 1, "ready": ready, "problems": problems, "policy": policy,
            "policy_digest": sha(policy) if policy else None, "policy_source": source, "identity_public": identity,
            "pack_digest": pack_digest(), "archon": version["stdout"].strip()[:80], "ready_drafts": ready_drafts,
            "forge_login": forge_login, "forge_actor": forge_actor,
            "forge_note": self.forge_note(),
            "checked_at": now()}
        if policy:
            self.save("policy.json", policy)
        self.save("preflight.json", result)
        if not ready:
            raise ValueError("Preflight failed: " + "; ".join(problems))
        return result

    @staticmethod
    def forge_note() -> str:
        if forge_mode() == "app":
            return ("GitHub App mode: gh, git and typed forge calls use fresh installation tokens from Archon's "
                    "credential helper, acting as " + str(app_login()))
        if forge_mode() == "token":
            return ("The automation account's token (FACTORY_GH_TOKEN) is used for gh and git; typed forge "
                    "calls must act as the same account")
        return ("FACTORY_GH_TOKEN is not set; gh and git use the machine's own "
                "credential, typed forge calls use Archon's, and the accounts are not compared")

    def forge_account(self, policy: dict[str, Any]) -> tuple[str | None, list[str]]:
        """With FACTORY_GH_TOKEN set or in App mode: the login (read once, only the login is kept) and the problems. The
        remote must be HTTPS when the run publishes: the token is the only credential the gate pushes with."""
        problems: list[str] = []
        if policy.get("publication", "pull-request") != "none":
            problems += [p for p in [forge_remote_problem(self.cwd, policy.get("target_remote", "origin"))[1]] if p]
        if forge_mode() == "app":
            if app_login() is None:
                problems.append(APP_SLUG_ENV + " is not set; App mode compares the account with <slug>[bot]")
            login = token_login(self.cwd)
            if login is None:
                problems.append("The App's login could not be read through Archon's credential helper"
                                + ("" if all(os.environ.get(n) for n in (CREDENTIAL_PORT_ENV, CREDENTIAL_ENV, APP_REPO_ENV)) else ": " + APP_PORT_HINT))
            return login, problems
        login = token_login(self.cwd)
        if login is None:
            problems.append("FACTORY_GH_TOKEN is not valid: gh could not read the account it belongs to")
        return login, problems

    def target_policy(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """The project policy as it is now on the target branch, not as an adopted or old run checkout has it: an old
        branch must not bring older, weaker rules. The checkout's copy only names the target. Without that remote the
        local target branch counts; a remote that cannot be fetched, or a target without the file, stops the run."""
        checkout, branch, ref, commit = fetched_target(self.cwd, lambda remote, branch, ref: self.fetch_branch(remote, branch, ref, 120))
        try:
            policy, source = load_policy(commit_reader(self.cwd, commit))
        except PolicyRefused as exc:
            if exc.code == "policy_missing":
                raise ValueError("Neither " + DESCRIPTOR_FILE + " nor " + POLICY_FILE + " is on " + branch) from None
            raise ValueError(exc.code + ": " + str(exc)) from None
        policy = validate_policy(policy)
        differs = sorted(k for k in set(policy) | set(checkout) if policy.get(k) != checkout.get(k))
        return policy, {**source, "ref": ref, "commit": commit, "checkout_differs": differs}

    def capacity(self, policy: dict[str, Any]) -> list[str]:
        """Refuse to start on a nearly full disk or a worktree pile-up; both cause failures unrelated to the change."""
        problems = []
        free_gb = shutil.disk_usage(self.cwd).free / 1e9
        if free_gb < policy.get("min_free_gb", 20):
            problems.append("Only %.0f GB disk free; at least %d GB needed" % (free_gb, policy.get("min_free_gb", 20)))
        worktrees = git(self.cwd, "worktree", "list", "--porcelain").count("\nworktree ") + 1
        if worktrees > policy.get("max_worktrees", 30):
            problems.append(str(worktrees) + " worktrees exist; clean up with tools/rcf_sweep.py before starting more runs")
        return problems

    @staticmethod
    def identity() -> dict[str, Any]:
        path = os.environ.get("FACTORY_SIGNING_CONFIG")
        if not path:
            raise ValueError("FACTORY_SIGNING_CONFIG is not set")
        identity = read_identity(path)
        key = Path(identity["private_key"]).expanduser()
        if key.stat().st_mode & 0o777 != 0o600:
            raise ValueError("The automation key must have mode 0600")
        for name in ("public_key", "allowed_signers"):
            if not Path(identity[name]).expanduser().is_file():
                raise ValueError(name + " is missing")
        return {"name": identity["name"], "email": identity["email"],
                "public_key": str(Path(identity["public_key"]).expanduser().resolve()),
                "allowed_signers": str(Path(identity["allowed_signers"]).expanduser().resolve())}

    @staticmethod
    def prove_signing() -> None:
        """Sign a throwaway payload with the automation key and verify it against the allowed signers, the way git
        verifies a commit. Everything happens in a temporary directory outside the repository."""
        identity = read_identity(os.environ["FACTORY_SIGNING_CONFIG"])
        key = str(Path(identity["private_key"]).expanduser().resolve())
        allowed = str(Path(identity["allowed_signers"]).expanduser().resolve())
        if key_fingerprint(key) != key_fingerprint(str(Path(identity["public_key"]).expanduser().resolve())):
            raise ValueError("public_key does not belong to the automation key")
        with tempfile.TemporaryDirectory(prefix="rcf-signing-") as tmp:
            payload = Path(tmp) / "payload"
            payload.write_text("radio-cps-factory preflight\n", encoding="utf-8")
            if execute(["ssh-keygen", "-Y", "sign", "-f", key, "-n", "git", str(payload)], Path(tmp), 30)["exit_code"] != 0:
                raise ValueError("The automation key cannot sign (it must be an unencrypted SSH private key)")
            signature = str(payload) + ".sig"
            found = execute(["ssh-keygen", "-Y", "find-principals", "-f", allowed, "-s", signature], Path(tmp), 30)
            for principal in found["stdout"].split("\n") if found["exit_code"] == 0 else []:
                if not principal.strip():
                    continue
                with open(payload, "rb") as message:
                    verified = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", allowed, "-I", principal.strip(), "-n", "git",
                                               "-s", signature], stdin=message, capture_output=True, timeout=30)
                if verified.returncode == 0:
                    return
        raise ValueError("allowed_signers does not accept the automation key: a signature made with it does not verify")

    def init(self, data: dict[str, Any]) -> dict[str, Any]:
        preflight = data.get("preflight") or {}
        if not preflight.get("ready"):
            raise ValueError("Preflight must pass before agents start")
        revision, prior = self.state.get()
        if prior.get("context"):
            self.restore_seed(prior["context"])  # a resumed run: finish removed the seed files
            return prior["context"]
        policy = preflight["policy"]
        if policy.get("publication", "pull-request") == "pull-request":
            # Before the stack and target_ref move the checkout: the branch that Archon cut stays at its start commit.
            take_run_branch(self.cwd, self.order_id, continues=lambda: self.own_pr(policy))
        # Before any agent starts: a seed that is not allowed or cannot be exported stops the run here.
        seed = self.export_seed(policy, data.get("seed"), data.get("seed_paths")) if data.get("seed") else None
        target_ref, parent = None, None
        if data.get("target_ref"):
            target_ref = data["target_ref"]
        else:
            parent = self.stack_parent(policy, bool(data.get("issue")))
            target_ref = parent.get("ref") if parent.get("status") in ("STACKED", "CONTINUES") else None
        reuse = str(data["reuse_spec"]).strip() if data.get("reuse_spec") else None
        pr_base = self.plan_base(policy, target_ref)
        if data.get("target_ref"):
            resolved = self.resolve_ref(policy, target_ref)
            self.refuse_dropping_own_pr(policy, resolved)
            # Like a stack parent: the oracle desk, the specification and the implementer see the target's tree.
            git(self.cwd, "reset", "-q", "--keep", resolved)
        files = spec_paths(self.cwd, policy)
        index = spec_index(self.cwd, files, policy)
        ids = sorted({i for found in index.values() for i in found})
        try:
            issue = intake.issue_number(data.get("issue"))
        except ValueError:  # the request node refuses an invalid issue input with its reason
            issue = None
        openspec = openspec_changes(self.cwd, issue)
        context = {"schema_version": 1, "order_id": self.order_id, "base_sha": self.head(),
            "policy": policy, "policy_digest": preflight["policy_digest"], "pack_digest": preflight["pack_digest"],
            "identity_public": preflight["identity_public"], "policy_source": preflight.get("policy_source"),
            "target_ref": target_ref, "stack_parent": parent,
            "spec_ids": ids, "spec_files": files, "spec_index": index, "openspec": openspec,
            "fixtures": self.fixture_digest(policy),
            "pr_base": pr_base, "seed": seed}
        self.save("context.json", context)
        self.put_state(revision, {"context": context, "stage": "NEW", "round": 0, "model": "sonnet",
                                  **({"reuse": {"run": reuse}} if reuse else {})})
        if reuse:
            self.reuse_spec(reuse)  # before any agent starts: a refused reuse stops the run here
        return {k: context[k] for k in ("order_id", "base_sha", "target_ref", "stack_parent", "pr_base", "seed",
                                        "openspec")} | {
            "oracle": bool(desk_ids(policy)), "oracles": desk_ids(policy), "spec_ids": len(ids),
            "spec_files": files}

    def denials(self, data: dict[str, Any]) -> dict[str, Any]:
        """Before any agent starts: write the agents' read denials into the checkout (issue #200). The node runs again on
        every resume (always_run), before the failed node runs again, because finish removed the file. Its output is the
        same every time, so a resume does not run the nodes after it again. The rules stay in the checkout only, never
        in an artifact or the run state."""
        write_agent_settings(self.policy(), self.cwd)
        return {"written": True}

    def request(self, data: dict[str, Any]) -> dict[str, Any]:
        """The request of the run for the agents: the run's message, or the title and body of the issue the intake gate
        checked (.shared/intake.py). The agents read this output, never the issue tracker. A run from an issue records
        the issue number in the run state, and publish puts `Fixes #<n>` in the PR body from there, never from agent text.
        The check IDs of the issue's `Baseline failing:` line go into the run state too; the baseline reads them there.
        The issue's `Seed:` and `Seed paths:` lines are exported as the run inputs seed and seed_paths are at init, before
        any agent starts, and the context records the seed."""
        got = intake.request(data, "deliver", self.cwd)
        if got["source"] == "issue":
            policy = self.policy()
            allowed = intake.baseline_line(got["request"], {c["id"] for c in [*policy["checks"], *oracle_checks(policy)]})
            seed = intake.seed_lines(got["request"])
            if seed:
                self.seed_from_issue(policy, *seed)
            self.update(intake={"issue": got["issue"], **({"baseline_allowed": allowed} if allowed else {})})
        return got

    def seed_from_issue(self, policy: dict[str, Any], seed: str, paths: str) -> None:
        """The seed of the issue's lines, with the checks of the run inputs (export_seed). The body is the one the intake
        gate read, last edited before the label was added. A run with the inputs too is refused: one source per run.
        A repeated node with the same lines keeps the recorded seed."""
        revision, state = self.state.get()
        context = state["context"]
        name, commit, patterns = parse_seed(seed, paths)
        recorded = context.get("seed")
        if recorded:
            if (recorded.get("from") == "issue" and (recorded["commit"], recorded["patterns"]) == (commit, patterns)
                    and self.resolve_project(name, self.registered_projects())[0] == recorded["project"]):
                self.restore_seed(context)
                return
            raise ValueError("The run has the inputs seed and seed_paths and the issue has Seed lines: give one of them")
        exported = self.export_seed(policy, seed, paths)
        context = {**context, "seed": {**exported, "from": "issue"}}
        self.save("context.json", context)
        self.put_state(revision, {**state, "context": context})
        self._cache.pop("context", None)

    def baseline(self, data: dict[str, Any]) -> dict[str, Any]:
        """Run the policy's checks and every oracle's checks on the untouched checkout, before any agent starts. A
        check that already fails at the base commit cannot be repaired by an implementer who is not meant to repair
        it, so a failure stops the run here (issue #199). Two ways go on with a failing baseline, for an order that
        repairs the target: the checks named in the issue (status ALLOWED; the owner approves them with the
        specification; any other failing check, and a named check that gave no result, still stops the run), or the input `baseline: continue` (every
        failing check). The run state records the failing check ids and every round's brief names them. A reused
        specification must have shown every named check that fails. An adopted run's failing check that passes once the
        target is merged in is no failure (fixed_on_target). A pass is stored in the project's state document, keyed by the base commit, the
        policy digest and the fixture digest, so a later run with the same key runs nothing. A failure is never stored
        or reused. The checks run as the checkpoint runs them (self.run: no device access, no factory secrets). No
        generate, QA setup or radio command runs. What the checks leave is undone as after a checkpoint."""
        mode = data.get("baseline")
        mode = "" if mode is None else mode
        if not isinstance(mode, str) or mode.strip() not in ("", "continue"):
            raise ValueError("The input baseline must be empty or continue, not " + json.dumps(mode)[:60])
        mode = mode.strip()
        policy = self.policy()
        revision, state = self.state.get()
        allowed = set((state.get("intake") or {}).get("baseline_allowed") or [])
        earlier = state.get("baseline")
        if isinstance(earlier, dict) and earlier.get("key") and (earlier["status"] in ("PASS", "ALLOWED")
                                                                  or mode == "continue"):
            # a resumed node
            return {k: earlier.get(k) for k in ("status", "failing", "failed", "allowed_failing", "reused_from", "ran",
                                                          "fixed_on_target")}
        commit = self.head()
        key = sha({"commit": commit, "policy": sha(policy), "fixtures": sha(self.fixture_digest(policy))})
        passed = self.baseline_passes()
        if key in passed:
            result = {"status": "PASS", "failing": [], "failed": [], "allowed_failing": [],
                      "reused_from": passed[key].get("run"), "ran": [], "fixed_on_target": []}
        else:
            before = set(changed(self.cwd))
            try:
                checks = [self.run(c) for c in policy["checks"]]
                oracle = [self.run_oracle_check(c) for c in oracle_checks(policy)]
            finally:
                cleaned = self.remove_check_output(before)
            stored = []
            for c in checks + oracle:
                path = self.artifacts / "baseline" / (c["id"] + ".log")
                path.parent.mkdir(parents=True, exist_ok=True)
                write_command_log(path, c["argv"], c["stdout"], c["stderr"])
                stored.append({"id": c["id"], "exit_code": c["exit_code"], "timed_out": c["timed_out"], "log": str(path),
                               "oracle": c.get("oracle"),
                               "digest": digest_lines(c["stdout"] + "\n" + c["stderr"]) if c["exit_code"] else []})
            failing = [c for c in stored if c["exit_code"] != 0]
            # `failing` also holds the checks that gave no result; `failed` only those that ran and failed or timed out.
            failed = [c["id"] for c in failing if c["exit_code"] is not None or c["timed_out"]]
            excepted = [i for i in failed if i in allowed]
            blocked = unexcused(failing, allowed)
            fixed = self.fixed_on_target(commit, [c["id"] for c in blocked if c["id"] in failed]) \
                if blocked and mode != "continue" and (self.context().get("stack_parent") or {}).get("status") == "CONTINUES" \
                else []
            fixed_ids = {f["id"] for f in fixed}
            failing = [c for c in failing if c["id"] not in fixed_ids]
            failed = [i for i in failed if i not in fixed_ids]
            blocked = [c for c in blocked if c["id"] not in fixed_ids]
            self.save("baseline/baseline.json", {"commit": commit, "key": key, "checks": stored, "cleaned": cleaned,
                                                 "allowed": sorted(allowed), "fixed_on_target": fixed,
                                                 "continued": bool(failing) and mode == "continue"})
            if blocked and mode != "continue":
                raise ValueError("Baseline failed: these checks fail or cannot run on the base commit, before any change: "
                                 + "; ".join(c["id"] + " (log " + c["log"] + ")" for c in blocked)
                                 + ". Repair the base first. For an order that repairs it, name them in the issue line "
                                 "`Baseline failing: <id>, <id>` (approved at the specification review), or start a run "
                                 "by hand with the input baseline set to continue.")
            result = {"status": "CONTINUE" if blocked else "ALLOWED" if failing else "PASS",
                      "failing": [c["id"] for c in failing],
                      "failed": failed,
                      "allowed_failing": excepted,
                      "reused_from": None, "ran": [c["id"] for c in stored], "fixed_on_target": fixed}
            if not failing and not fixed:
                self.baseline_remember(key, commit, result["ran"])
        # Only reuse_spec approves a specification before the baseline. That approval covers only what it showed.
        if result["allowed_failing"] and state.get("approved_spec_digest"):
            unshown = sorted(set(result["allowed_failing"])
                             - set(self.approved().get("baseline_failing_allowed") or []))
            if unshown:
                raise ValueError("reuse_spec " + state["reuse"]["run"] + " was not approved for these failing baseline "
                                 "checks: " + ", ".join(unshown) + ". Start the run without reuse_spec.")
        revision, state = self.state.get()
        state["baseline"] = {**result, "key": key}
        self.put_state(revision, state)
        return result

    def baseline_blocked(self) -> tuple[list[str], str]:
        """The check ids that stopped the baseline and the base commit, from the baseline record; ([], "") when the
        record is missing, is not of this checkout's commit, or the run went on (`baseline: continue`). Only the policy's
        and the oracles' check ids are kept."""
        try:
            record = self.read("baseline/baseline.json")
            commit = record["commit"]
            if record["continued"] or commit != self.head() or not intake.COMMIT.fullmatch(commit):
                return [], ""
            policy = self.policy()
            known = {c["id"] for c in [*policy["checks"], *oracle_checks(policy)]}
            fixed = {f["id"] for f in record["fixed_on_target"]}
            ids = [c["id"] for c in unexcused(record["checks"], set(record["allowed"])) if c["id"] in known and c["id"] not in fixed]
        except (OSError, ValueError, KeyError, TypeError):
            return [], ""
        return ids, commit

    def fixed_on_target(self, commit: str, ids: list[str]) -> list[dict[str, str]]:
        """An adopted run's checks that fail on its branch head and pass once the current target is merged in: the sync
        merge brings that fix, so they are no baseline failure. The checks run again on the merge of the target into
        the checkout (or on the target tip when the merge conflicts), in a temporary state that is undone, also when a
        check raises. Returns each fixed check with the branch head and the target commit."""
        if not ids:
            return []
        _, target = self.target()
        if execute(["git", "merge-base", "--is-ancestor", target, commit], self.cwd)["exit_code"] == 0:
            return []  # the checkout already holds the target: nothing it could fix
        policy = self.policy()
        branch = execute(["git", "symbolic-ref", "-q", "--short", "HEAD"], self.cwd)["stdout"].strip() or commit
        merged = execute(["git", "--attr-source=" + target, "merge", "--no-ff", "--no-commit", target], self.cwd)
        results: list[dict[str, Any]] = []
        try:
            if merged["exit_code"] != 0:
                if self.merging():
                    execute(["git", "merge", "--abort"], self.cwd)
                git(self.cwd, "checkout", "-q", "--detach", target)
            before = set(changed(self.cwd))
            try:
                results = [self.run(c) for c in policy["checks"] if c["id"] in ids] \
                    + [self.run_oracle_check(c) for c in oracle_checks(policy) if c["id"] in ids]
            finally:
                self.remove_check_output(before)
        finally:
            git(self.cwd, "reset", "-q", "--hard")  # the checkout was clean on entry; this also ends the merge and drops a rewrite of a staged file
            git(self.cwd, "checkout", "-q", branch)
            if self.head() != commit or changed(self.cwd):
                raise ValueError("The checkout is not back at " + commit[:12] + " after the checks on the target")
        return [{"id": c["id"], "commit": commit, "target": target} for c in results if c["exit_code"] == 0]

    def baseline_passes(self) -> dict[str, Any]:
        """The stored passes, by key. A store that cannot be read or has an odd shape holds none: the checks run."""
        try:
            _, value = self.baselines.get()
        except (ValueError, KeyError, OSError, subprocess.SubprocessError):
            return {}
        passes = value.get("passes") if isinstance(value, dict) else None
        return passes if isinstance(passes, dict) else {}

    def baseline_remember(self, key: str, commit: str, ran: list[str]) -> None:
        """Store a pass. Two runs may write at once: the second one reads again. A store that cannot be written only
        costs a later run its reuse."""
        for _ in range(2):
            try:
                revision, value = self.baselines.get()
                passes = value.get("passes") if isinstance(value.get("passes"), dict) else {}
                passes[key] = {"run": self.order_id, "commit": commit, "checks": ran, "at": now()}
                self.baselines.put(revision, {"passes": dict(list(passes.items())[-BASELINE_KEPT:])})
                return
            except (ValueError, KeyError, OSError, subprocess.SubprocessError):
                continue

    # -- seed sources
    def registered_projects(self) -> list[dict[str, Any]]:
        """Archon's own project list."""
        listed = execute(["archon", "project", "list", "--json"], self.cwd, timeout=60)
        projects = archon_projects(listed["stdout"]) if listed["exit_code"] == 0 else None
        if projects is None:
            raise ValueError("The Archon project list could not be read")
        return projects

    def resolve_project(self, name: str, projects: list[dict[str, Any]]) -> tuple[str, Path]:
        """A registered project by its full key (owner/name) or by its name alone, the last segment of the key, so
        that a tracked policy need not name the owner. A name that fits more than one project stops the run."""
        exact = [p for p in projects if p["key"] == name]
        found = exact or ([p for p in projects if str(p["key"]).split("/")[-1] == name] if "/" not in name else [])
        if len(found) != 1:
            raise ValueError("Seed project " + name + (" is not a registered Archon project" if not found else
                             " fits more than one registered Archon project; use the full key"))
        return str(found[0]["key"]), Path(str(found[0]["path"]))

    def export_seed(self, policy: dict[str, Any], seed: Any, paths: Any) -> dict[str, Any]:
        """Copy the named files of the seed project at one commit into the run's artifacts, from git objects only.
        Records project, commit, patterns and a sha256 per file in seed.json."""
        name, commit, patterns = parse_seed(seed, paths)
        # Both sides resolve to registered projects: an allowlist entry and the seed may each be a key or a name.
        projects = self.registered_projects()
        key, source = self.resolve_project(name, projects)
        allowed = {self.resolve_project(entry, projects)[0] for entry in policy.get("seed_sources", [])}
        if key not in allowed:
            raise ValueError("Seed project " + name + " is not in the policy's seed_sources")
        kind = execute(["git", "cat-file", "-t", commit], source)
        if kind["exit_code"] != 0 or kind["stdout"].strip() != "commit":
            raise ValueError("Seed commit " + commit + " is not a commit of " + key)
        files = []
        for entry in git(source, "ls-tree", "-r", "-z", "--full-tree", commit).split("\0"):
            if not entry:
                continue
            meta, name = entry.split("\t", 1)
            mode, kind, obj = meta.split()
            # Regular files only: a symlink could point anywhere, and a submodule is another repository.
            if kind == "blob" and mode in ("100644", "100755") and matches(name, patterns):
                files.append((name, obj))
        unmatched = [p for p in patterns if not any(matches(name, [p]) for name, _ in files)]
        if unmatched:
            raise ValueError("Seed paths match no file at " + commit[:12] + ": " + ", ".join(unmatched[:10]))
        if len(files) > SEED_MAX_FILES:
            raise ValueError("The seed has " + str(len(files)) + " files; at most " + str(SEED_MAX_FILES))
        target = self.artifacts / SEED_DIR
        if target.exists():
            shutil.rmtree(target)
        recorded, total = [], 0
        for name, obj in sorted(files):
            blob = subprocess.run(["git", "-C", str(source), "cat-file", "blob", obj], capture_output=True, check=True,
                                  timeout=60).stdout
            total += len(blob)
            if total > SEED_MAX_BYTES:
                shutil.rmtree(target, ignore_errors=True)
                raise ValueError("The seed is larger than " + str(SEED_MAX_BYTES // (1024 * 1024)) + " MB")
            path = (target / name).resolve()
            if target.resolve() not in path.parents:
                shutil.rmtree(target, ignore_errors=True)
                raise ValueError("Seed path leaves the seed directory: " + name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(blob)
            path.chmod(0o444)
            recorded.append({"path": name, "sha256": hashlib.sha256(blob).hexdigest(), "bytes": len(blob)})
        manifest = {"project": key, "commit": commit, "patterns": patterns, "files": recorded}
        self.save("seed.json", manifest)
        # The run state keeps the digest of the file list: the seed is checked against it, not against seed.json.
        return {"project": key, "commit": commit, "patterns": patterns, "files": len(recorded),
                "digest": sha(recorded), "dir": str(target)}

    def restore_seed(self, context: dict[str, Any]) -> None:
        """The seed as recorded at init: a resumed run (finish removed the files) or a round after an agent changed a
        file gets the same project, commit and patterns again, and the same files (digest in the run state)."""
        seed = context.get("seed")
        if not seed or self.seed_intact(seed):
            return
        again = self.export_seed(context["policy"], seed["project"] + "@" + seed["commit"], ",".join(seed["patterns"]))
        if again["digest"] != seed["digest"]:
            raise ValueError("The seed changed since the run started")

    def seed_intact(self, seed: dict[str, Any]) -> bool:
        """seed.json matches the digest in the run state, and every listed file is present with its hash, alone."""
        target = self.artifacts / SEED_DIR
        try:
            recorded = self.read("seed.json")["files"]
        except (OSError, ValueError, KeyError, TypeError):
            return False
        if not target.is_dir() or sha(recorded) != seed.get("digest"):
            return False
        present = {str(p.relative_to(target)) for p in target.rglob("*") if p.is_file() or p.is_symlink()}
        return present == {f["path"] for f in recorded} and all(
            not (target / f["path"]).is_symlink()
            and hashlib.sha256((target / f["path"]).read_bytes()).hexdigest() == f["sha256"] for f in recorded)

    def plan_base(self, policy: dict[str, Any], target_ref: str | None) -> dict[str, Any]:
        """Which branch the PR will go to, decided at the start. A target_ref that exists only here (the kept
        branch of an earlier, unpublished run) gives a PR to target_branch that carries that branch's commits."""
        remote, main = policy.get("target_remote", "origin"), policy.get("target_branch", "main")
        if not target_ref:
            return {"branch": main, "carried": None}
        if not isinstance(target_ref, str) or not re.fullmatch(r"refs/(heads|remotes)/[A-Za-z0-9._/-]+", target_ref) \
                or ".." in target_ref:
            raise ValueError("target_ref must be refs/heads/<branch> or refs/remotes/<remote>/<branch>")
        branch = target_ref.removeprefix("refs/remotes/" + remote + "/").removeprefix("refs/heads/")
        if self.on_remote(remote, branch):
            return {"branch": branch, "carried": None}
        if not target_ref.startswith("refs/heads/") or execute(
                ["git", "rev-parse", "--verify", "--quiet", target_ref + "^{commit}"], self.cwd)["exit_code"] != 0:
            raise ValueError("target_ref " + target_ref + " is neither a branch in this checkout nor on " + remote)
        count = git(self.cwd, "rev-list", "--count", target_ref, "--not", "--remotes=" + remote)
        return {"branch": main, "carried": {"branch": branch, "commits": int(count)}}

    def resolve_ref(self, policy: dict[str, Any], target_ref: str) -> str:
        """The commit of a validated target_ref: a local branch as it is here, a remote branch freshly fetched."""
        remote = policy.get("target_remote", "origin")
        if target_ref.startswith("refs/heads/") and execute(
                ["git", "rev-parse", "--verify", "--quiet", target_ref + "^{commit}"], self.cwd)["exit_code"] == 0:
            return git(self.cwd, "rev-parse", "--verify", target_ref + "^{commit}")
        branch = target_ref.removeprefix("refs/remotes/" + remote + "/").removeprefix("refs/heads/")
        tracking = "refs/remotes/" + remote + "/" + branch
        self.fetch_branch(remote, branch, tracking, check=True)
        return git(self.cwd, "rev-parse", "--verify", tracking + "^{commit}")

    def fixture_digest(self, policy: dict[str, Any]) -> dict[str, str]:
        files = git(self.cwd, "ls-files", "-z").split("\0")
        return {name: hashlib.sha256((self.cwd / name).read_bytes()).hexdigest()
                for name in files if name and matches(name, fixture_globs(policy))}

    # -- oracle desk (child workflow)
    def oracle_questions(self, data: dict[str, Any]) -> dict[str, Any]:
        report = data.get("report") or {}
        questions = report.get("questions", [])
        if not isinstance(questions, list) or len(questions) > 12:
            raise ValueError("At most 12 oracle questions per order")
        desks = desk_ids(self.policy())
        if not desks:
            result = {"schema_version": 1, "ask": False, "questions": [], "groups": []}
            self.save("oracle/questions.json", result)
            return result
        ids, clean = set(), []
        for q in questions:
            if (not isinstance(q, dict) or not re.fullmatch(r"Q\d{1,2}", str(q.get("id")))
                    or not 0 < len(str(q.get("question", ""))) <= 400 or q["id"] in ids):
                raise ValueError("Oracle questions need unique ids Q1.. and a question of at most 400 characters")
            oracle = q.get("oracle") or (desks[0] if len(desks) == 1 else None)
            if oracle not in desks:
                raise ValueError("Question " + q["id"] + " must name one of the oracles: " + ", ".join(desks))
            ids.add(q["id"])
            clean.append({"id": q["id"], "question": q["question"], "oracle": oracle})
        # One child per oracle: each oracle desk sees only its own questions.
        groups = [{"oracle": o, "questions": [{"id": q["id"], "question": q["question"]} for q in clean if q["oracle"] == o],
                   "fixture_ids": self.fixture_ids(o)} for o in desks if any(q["oracle"] == o for q in clean)]
        result = {"schema_version": 1, "ask": bool(groups), "questions": clean, "groups": groups}
        self.save("oracle/questions.json", result)
        return result

    def oracle_answers(self, data: dict[str, Any]) -> dict[str, Any]:
        """Receives the children's filtered results and filters each again with its own oracle's questions,
        since nothing unfiltered may enter this run. A failed or missing child leaves its questions unanswered and its oracle in `failed`."""
        groups = (data.get("questions") or {}).get("groups", [])
        children = data.get("answers") if isinstance(data.get("answers"), list) else []
        answers, withheld, unanswered, failed = [], [], [], []
        for group in groups:
            oracle = group["oracle"]
            child = next((c for c in children if isinstance(c, dict) and not c.get("archon_failed")
                          and c.get("oracle") == oracle), None)
            if child is None:
                failed.append(oracle)
                unanswered += [q["id"] for q in group["questions"]]
                continue
            again = leakguard.filter_answers(group["questions"], child.get("answers", []), self.terms(),
                                             set(self.fixture_ids(oracle)))
            earlier = [w for w in child.get("withheld", []) if isinstance(w, dict) and set(w) == {"question_id", "reasons"}]
            answers += [{**a, "oracle": oracle} for a in again["answers"]]
            withheld += [{**w, "oracle": oracle} for w in again["withheld"] + earlier]
            unanswered += sorted(set(again["unanswered"]) - {w["question_id"] for w in earlier})
        result = {"schema_version": 1, "answers": answers, "withheld": withheld, "unanswered": sorted(unanswered),
                  "failed": sorted(set(failed))}
        self.save("oracle/answers.json", result)
        self.update(oracle={"answered": len(answers), "withheld": len(withheld)})
        return result

    def fixture_ids(self, oracle: str | None = None) -> list[str]:
        """Fixture IDs from the manifests among one oracle's fixtures (all oracles when None)."""
        entries = [e for e in oracles(self.policy()) if oracle in (None, e["id"])]
        globs = [g for e in entries for g in e["fixtures"]]
        ids: list[str] = []
        for name in sorted(self.context()["fixtures"]):
            if not name.endswith("manifest.json") or not matches(name, globs):
                continue
            try:
                ids += [str(x.get("id")) for x in json.loads((self.cwd / name).read_text(encoding="utf-8")).get("fixtures", [])]
            except (OSError, ValueError, AttributeError):
                pass
        return ids

    # -- specification
    def companions(self, paths: list[str], limit: int = CO_CHANGE_LIMIT) -> list[dict[str, Any]]:
        """Files that the recent history changed together with the given paths or globs and that none of them matches
        (issue #186). Each with the listed path it goes with most often: changed together in `together` of the `of`
        commits that changed that path. Only files that exist now. Merge commits and bulk commits do not count."""
        log = execute(["git", "log", "--no-merges", "-n", str(CO_CHANGE_COMMITS), "--format=%x00", "--name-only", "HEAD"],
                      self.cwd)["stdout"]
        commits = [names for names in ({n for n in chunk.split("\n") if n} for chunk in log.split("\0")[1:])
                   if 0 < len(names) <= CO_CHANGE_WIDEST]
        existing = set(git(self.cwd, "ls-files", "-z").split("\0"))
        patterns = list(dict.fromkeys(paths))
        regexes = [glob_regex(p) for p in patterns]
        # Each name is matched once against every pattern: a commit can name hundreds of files.
        hits = {name: {k for k, r in enumerate(regexes) if r.fullmatch(name)} for name in set().union(*commits)}
        touching = [0] * len(patterns)
        counts: list[dict[str, int]] = [{} for _ in patterns]
        for names in commits:
            listed = set().union(*(hits[n] for n in names))
            others = [n for n in names if not hits[n] and n in existing]
            for k in listed:
                touching[k] += 1
                for name in others:
                    counts[k][name] = counts[k].get(name, 0) + 1
        best: dict[str, tuple[float, int, int, str]] = {}
        for k, pattern in enumerate(patterns):
            for name, together in counts[k].items():
                share = together / touching[k]
                if together >= CO_CHANGE_MIN and share >= CO_CHANGE_SHARE and (share, together) > best.get(name, (0, 0, 0, ""))[:2]:
                    best[name] = (share, together, touching[k], pattern)
        ranked = sorted(best.items(), key=lambda x: (-x[1][0], -x[1][1], x[0]))[:limit]
        return [{"path": name, "with": pattern, "together": together, "of": of}
                for name, (_, together, of, pattern) in ranked]

    def co_changes(self, data: dict[str, Any]) -> dict[str, Any]:
        """The specification agent's tool (issue #186): companions of the paths it intends to list."""
        paths = data.get("paths")
        if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths) or len(paths) > 200:
            raise ValueError("paths must be the list of affected paths or globs, 1 to 200 of them")
        return {"companions": self.companions(paths), "commits_read": CO_CHANGE_COMMITS}

    def spec(self, data: dict[str, Any]) -> dict[str, Any]:
        """The specification gate (spec_check). When the owner is asked, the full specification is published
        (publish_spec) and review is the short plain ask (.shared/ask.py). The approval binds to the spec digest,
        never to the ask."""
        check = self.spec_check(data)
        parts = check.pop("ask")
        if not check["owner"]:
            return {**check, "review": ""}  # no wait shows it
        check["review"] = ask.ask_for(self.publish_spec(), parts["decided"], parts["why"], parts["decisions"],
                                      what="full specification", summary=parts["summary"], counted=parts["counted"],
                                      extras=parts["extras"])
        return check

    def publish_spec(self) -> dict[str, Any]:
        """Publish the full specification of this round (00-specification.md, publish_ask_detail)."""
        state = self.state.get()[1]
        return self.publish_ask_detail(SPEC_DETAIL, "rcf-deliver run " + self.order_id + ": the specification of round "
                                       + str(state.get("spec_round", 1)) + " (digest " + state["spec_digest"][:12]
                                       + ") waits for the owner's decision. Approve or reject in the run, not here.")

    def publish_ask_detail(self, artifact: str, header: str) -> dict[str, Any]:
        """Publish the full detail of an ask, the run artifact artifact (a path relative to the run's artifacts), with
        header once (ask.publish_detail): a gate that runs again, or asks again, with the same header and text reuses
        the record in state ask_detail[artifact]. The record holds reason codes, never text."""
        text = (self.artifacts / artifact).read_text(encoding="utf-8")
        digest = sha(header + "\n\n" + text)
        state = self.state.get()[1]
        earlier = (state.get("ask_detail") or {}).get(artifact) or {}
        if earlier.get("sha") == digest:
            return earlier
        published = ask.publish_detail(
            text, kind=(self.context().get("policy_source") or {}).get("profile"),
            issue=(state.get("intake") or {}).get("issue"), cwd=self.cwd,
            scan=(self.terms(), self.allow(), self.literals()), artifact=artifact, header=header)
        record = {"sha": digest, **published}
        revision, state = self.state.get()
        state["ask_detail"] = {**(state.get("ask_detail") or {}), artifact: record}
        self.put_state(revision, state)
        return record

    def spec_check(self, data: dict[str, Any]) -> dict[str, Any]:
        """Check the specification agent's report, write spec.json, its digest and the full specification
        (00-specification.md). The check carries the parts of the owner's ask (ask); spec builds the ask from them."""
        report, policy, context = data.get("report") or {}, self.policy(), self.context()
        problems, reasons = [], []
        if report.get("status") not in ("READY", "QUESTIONS"):
            raise ValueError("Specification status must be READY or QUESTIONS")
        if not COMMIT_MESSAGE.fullmatch(str(report.get("commit_message", ""))):
            problems.append("commit_message must be a Conventional Commit subject, type(scope): summary, with a summary "
                            "of 3 to 99 characters. The type is one of " + ", ".join(COMMIT_TYPES)
                            + "; the scope is optional, in lowercase without spaces")
        reqs = report.get("requirements", [])
        if not isinstance(reqs, list) or not reqs:
            problems.append("At least one requirement is needed")
            reqs = []
        # The text publish sends: the commit message (commit subjects and PR title), the summary and the requirement
        # table of the PR body. The same scan runs here, so a finding costs a rework and not every round of the run.
        # Field and reason codes only, never the matched text.
        table = "\n".join(" ".join(str(x) for x in (r.get("id"), *(r.get("spec_refs") if isinstance(r.get("spec_refs"), list)
                          else []), r.get("verification"))) for r in reqs if isinstance(r, dict))
        for found in leakguard.scan_outbound({"title": str(report.get("title") or ""),
                                              "commit_message": str(report.get("commit_message") or ""),
                                              "summary": str(report.get("summary") or ""),
                                              "requirements (id, spec_refs, verification)": table,
                                              "change_dir": str(report.get("change_dir") or "")}, self.terms(), self.allow(),
                                             self.literals()):
            problems.append(found["field"] + " fails the outbound leak filter (" + "/".join(found["reasons"])
                            + "). Publish would refuse it: write it without that content")
        known, ids = set(context["spec_ids"]), set()
        check_ids = {c["id"] for c in policy["checks"]}
        for r in reqs:
            rid = r.get("id")
            if not re.fullmatch(r"REQ-\d{1,3}", str(rid)) or rid in ids:
                problems.append("Requirement ids must be unique REQ-n: " + str(rid))
            ids.add(rid)
            refs = r.get("spec_refs", [])
            if not isinstance(refs, list) or not refs:
                problems.append(str(rid) + " must name the project specification IDs it implements, or [\"new\"]")
            elif refs != ["new"] and set(refs) - known:
                problems.append(str(rid) + " names unknown specification IDs: " + ", ".join(sorted(set(refs) - known)))
            # A declared change of the behaviour its spec_refs describe: the checkpoint's OpenSpec rules hold the
            # round to a change of their spec files. ["new"] always declares one.
            if "spec_change" in r:
                if not (context.get("openspec") or {}).get("present"):
                    problems.append(str(rid) + ": spec_change needs openspec/")
                elif refs == ["new"]:
                    problems.append(str(rid) + ": spec_change is implied by [\"new\"]")
                elif r["spec_change"] is not True:
                    problems.append(str(rid) + ": spec_change must be true, or left out")
            if not r.get("acceptance"):
                problems.append(str(rid) + " has no acceptance criteria")
            method = str(r.get("verification", ""))
            with_checks = [e["id"] for e in oracles(policy) if e["checks"]]
            radio_ids = [c["id"] for r in radios(policy) for c in r["checks"]]
            if method not in ("test", "oracle") and not (method.startswith("check:") and method[6:] in check_ids) \
                    and not (method.startswith("oracle:") and method[7:] in with_checks) \
                    and not (method.startswith("radio:") and method[6:] in radio_ids):
                problems.append(str(rid) + " verification must be test, oracle, oracle:<id>, radio:<radio check id> "
                                "or check:<policy check id>")
            if method == "oracle" and not with_checks:
                problems.append(str(rid) + " uses oracle verification but the policy has no oracle checks")
        # Commit trailers the owner approves with the specification (issue #187): every round's commit carries them.
        trailers = report.get("trailers") or []
        rules = trailer_rules(policy)
        if not isinstance(trailers, list) or len(trailers) > TRAILERS_MAX or not all(isinstance(t, dict) for t in trailers):
            problems.append("trailers must be a list of at most " + str(TRAILERS_MAX) + " {key, value} objects")
            trailers = []
        trailers = [{"key": str(t.get("key", ""))[:40], "value": t.get("value")} for t in trailers]
        keys = [t["key"] for t in trailers]
        problems += ["trailers: " + k + " is given twice" for k in sorted({k for k in keys if keys.count(k) > 1})]
        problems += ["trailers: " + x for x in (self.trailer_problem(t["key"], t["value"], rules) for t in trailers) if x]
        trailers = [{"key": t["key"], "value": t["value"].strip()} for t in trailers if isinstance(t["value"], str)]
        affected = [p for p in report.get("affected_paths", []) if isinstance(p, str)]
        if not affected:
            problems.append("affected_paths must list the files or globs the change will touch")
        change, facts = report.get("change_dir") or None, context.get("openspec") or {}
        problems += self.change_dir_problems(change, facts, affected)
        # The policy's always-affected globs join every specification (issue #194). They do not count toward the
        # size limit: the owner chose them once, in the policy.
        always = list(policy.get("always_affected", []))
        own = len([p for p in affected if p not in always])
        affected += [p for p in always if p not in affected]
        protected = overlapping(affected, policy.get("protected_paths", []))
        if protected:
            problems.append("The change needs protected paths, which only the owner may change: " + "; ".join(protected))
        safety_pairs = overlapping(affected, policy.get("safety_paths", []))
        safety = bool(safety_pairs)
        if safety:
            covered = {ref for r in reqs for ref in r.get("spec_refs", [])}
            missing = sorted(set(policy.get("safety_requirements", [])) - covered)
            if missing:
                problems.append("The change touches safety paths (" + "; ".join(safety_pairs) + "); add requirements for "
                                + ", ".join(missing))
            if policy.get("approve_safety_changes", True):
                reasons.append("The change touches radio-safety paths")
        carried = (self.context().get("pr_base") or {}).get("carried")
        carried_reason = None
        if carried:
            carried_reason = ("The PR will go to " + self.context()["pr_base"]["branch"] + " and also carry "
                              + str(carried["commits"]) + " unpublished commits of " + carried["branch"] + " (an earlier run)")
            reasons.append(carried_reason)
        # A large order is hard to review and to repair in the round budget: the owner decides whether to split it.
        sizes = [str(count) + " " + label + " (more than " + str(limit) + ")" for count, label, limit in (
            (len(reqs), "requirements", policy.get("approve_over_requirements", APPROVE_OVER_REQUIREMENTS)),
            (own, "affected paths", policy.get("approve_over_affected_paths", APPROVE_OVER_AFFECTED_PATHS)))
            if count > limit]
        if sizes:
            reasons.append("The order is large: " + ", ".join(sizes))
        decided_reason = "Decisions for the owner: " + "; ".join(str(d) for d in report.get("decisions") or [])
        if report.get("decisions"):
            reasons.append(decided_reason)
        if report.get("dependencies"):
            reasons.append("New dependencies: " + ", ".join(str(d) for d in report["dependencies"]))
        radio_used = radio_checks_for(reqs, policy)
        # Only the radios this order verifies with need their port variable, before any code is written. The
        # specification agent cannot set a variable: the owner sees this stop at once.
        ports = radio_port_problems(policy, {c["radio"] for c in radio_used})
        problems += ports
        if radio_used:
            # The radio must be connected by hand and sometimes operated during a transfer: always plan it with the owner.
            reasons.append("Needs a radio session with you, after every check, oracle check and independent QA passed. "
                           + radio_session_text(policy, radio_used))
        # The named checks that failed on the base commit, from the baseline gate: the owner approves the exception.
        allowed = (self.state.get()[1].get("baseline") or {}).get("allowed_failing") or []
        if allowed:
            reasons.append("The base commit already fails these checks, named in the issue: " + ", ".join(allowed)
                           + ". The run repairs them: the candidate is ready only when they pass")
        oracle = self.state.get()[1].get("oracle") or {}
        status = "READY" if report.get("status") == "READY" and not problems and not report.get("questions") else "STOP"
        spec = {"schema_version": 1, "radio_checks": [c["id"] for c in radio_used], "title": report.get("title"), "commit_message": report.get("commit_message"),
                "summary": report.get("summary"), "requirements": reqs, "affected_paths": affected,
                "safety": safety, "dependencies": report.get("dependencies", []), "decisions": report.get("decisions", []),
                **({"change_dir": change} if change else {}), **({"trailers": trailers} if trailers else {}),
                **({"baseline_failing_allowed": allowed} if allowed else {})}
        # The run has an OpenSpec change to archive when its change directory is already active, whatever the
        # requirements declare, or when a requirement declares a change of behaviour (openspec_problems).
        declared = any(r.get("spec_change") is True or r.get("spec_refs") == ["new"] for r in reqs if isinstance(r, dict))
        change_line = ([] if not change else
                       ["OpenSpec change: " + str(change) + " (continued); the run archives it"]
                       if str(change)[len(OPENSPEC_CHANGES):-1] in facts.get("active", []) else
                       ["OpenSpec change: " + str(change) + " (new); the run archives it"] if declared else
                       ["OpenSpec change: none is written (no requirement has spec_change or [\"new\"])"])
        # Information for the owner only: it never stops the specification or changes it (issue #186).
        companions = self.companions(affected, 10) if affected else []
        refused = (self.state.get()[1].get("spec_rework") or {}).get("owner_text_refused")
        source = self.context().get("policy_source") or {}
        policy_note = ("This run uses the project policy of " + source["ref"].split("/")[-1] + " at "
                       + source["commit"][:12] + "; the run checkout's copy differs in: " + ", ".join(source["checkout_differs"])
                       if source.get("checkout_differs") else "")
        review = "\n".join(
            (["**" + refused + "**", ""] if refused else [])
            + (["*" + policy_note + "*", ""] if policy_note else [])
            + ["# " + str(report.get("title")), "", str(report.get("summary", "")), ""]
            + (["**Owner approval needed because:**"] + ["- " + r for r in reasons] + [""] if reasons else [])
            + (["**Stopped:**"] + ["- " + p for p in problems] + ["- Question: " + str(q) for q in report.get("questions", [])] + [""]
               if status == "STOP" else [])
            + ["| Requirement | Implements | Verification | Statement |", "|---|---|---|---|"]
            + ["| " + str(r.get("id")) + " | " + ", ".join(r.get("spec_refs", []))
               + (" (changes spec)" if r.get("spec_change") is True else "") + " | " + str(r.get("verification"))
               + " | " + str(r.get("statement", "")).replace("|", "/") + " |" for r in reqs]
            + ["", "Affected: " + ", ".join(p for p in affected if p not in always)]
            + change_line
            + (["Always affected (policy `always_affected`): " + ", ".join(always)] if always else [])
            + (["Commit trailers on every round's commit: " + "; ".join(t["key"] + ": " + t["value"] for t in trailers)]
               if trailers else [])
            + (["Often changed together with the affected paths, but not listed: " + "; ".join(
                c["path"] + " (" + str(c["together"]) + " of " + str(c["of"]) + " commits with " + c["with"] + ")"
                for c in companions)] if companions else [])
            + ["Model for implementation: " + ("opus" if safety else "sonnet"),
               "Oracle answers used: " + str(oracle.get("answered", 0)) + ", withheld by the leak filter: " + str(oracle.get("withheld", 0))])
        (self.artifacts / SPEC_DETAIL).write_text(review + "\n", encoding="utf-8")
        self.save("spec.json", spec)
        self.update(stage="SPECIFIED", spec_digest=sha(spec), model="sonnet")
        questions = [str(q) for q in report.get("questions", [])]
        approval = bool(reasons) and status == "READY"
        # The owner is asked to approve, or to answer questions. Gate problems alone go back to the specification
        # agent without the owner while reworks are left; the last stop is shown to the owner.
        last = self.state.get()[1].get("spec_round", 1) > SPEC_REWORKS
        owner = approval or (status == "STOP" and (bool(questions) or last or bool(ports)))
        check = {"status": status, "approval_required": approval, "owner": owner, "questions": questions,
                 "reasons": reasons, "problems": problems, "safety": safety, "carried_reason": carried_reason}
        # The parts of the owner's ask (spec). The numbered decisions say what the decisions reason says.
        stopped = status == "STOP"
        check["ask"] = {
            "decided": ("The specification \"" + str(report.get("title")) + "\" stopped before code was written. " if stopped
                        else "Approve the specification \"" + str(report.get("title")) + "\" before code is written. ")
                       + SPEC_ASK_HOW,
            "summary": str(report.get("summary", "")),
            "why": [*([refused] if refused else []), *[r for r in reasons if r != decided_reason],
                    *(problems if stopped else [])],
            "decisions": [*map(str, report.get("decisions") or []), *["Question: " + q for q in questions]],
            "counted": ("requirements", [str(r.get("id")) + " (" + str(r.get("verification")) + "): "
                                         + str(r.get("statement", "")) for r in reqs]),
            "extras": ["Affected: " + ", ".join(p for p in affected if p not in always)]
                      + change_line
                      + (["Always affected (policy always_affected): " + ", ".join(always)] if always else [])
                      + (["Commit trailers on every round's commit: " + "; ".join(t["key"] + ": " + t["value"] for t in trailers)]
                         if trailers else [])
                      + (["Often changed together with the affected paths, but not listed: " + "; ".join(
                          c["path"] + " (" + str(c["together"]) + " of " + str(c["of"]) + " commits with " + c["with"] + ")"
                          for c in companions)] if companions else [])}
        # The reasons about the specification itself stay in the state: a later run may reuse this approval (reuse_spec).
        self.update(spec_check={**{k: check[k] for k in ("status", "approval_required", "owner", "questions", "problems")},
                                "reasons": [r for r in reasons if r != carried_reason][:20],
                                "round": self.state.get()[1].get("spec_round", 1), "digest": sha(spec)})
        return check

    def change_dir_problems(self, change: Any, facts: dict[str, Any], affected: list[str]) -> list[str]:
        """The rules of the specification's OpenSpec change directory, against the base tree's facts (openspec_changes).
        A project with openspec/ names exactly one change directory, openspec/changes/<issue>-<slug>/ (<slug> without
        an issue) that is no symlink, lists it in affected_paths, and continues the issue's active change instead of
        opening a second one. Without openspec/ the field is refused, and a specification without it is unchanged."""
        if not facts.get("present"):
            return ["change_dir is only for a project with openspec/"] if change else []
        if not change:
            return ["change_dir must name the OpenSpec change directory, " + OPENSPEC_CHANGES + "<issue>-<slug>/"]
        issue, mine = facts.get("issue"), facts.get("mine") or []
        problems = []
        if len(mine) > 1:
            problems.append("The branch has " + str(len(mine)) + " active changes of issue #" + str(issue) + " ("
                            + ", ".join(mine) + "); at most one may belong to the issue")
        prefix = str(issue) + "-" if issue is not None else ""
        found = re.fullmatch(re.escape(OPENSPEC_CHANGES) + "(" + re.escape(prefix) + CHANGE_SLUG + ")/", change) \
            if isinstance(change, str) else None
        if not found or len(found[1]) > CHANGE_NAME_MAX or found[1] == "archive":
            return problems + ["change_dir must be " + OPENSPEC_CHANGES + "<name>/ with the name " + prefix + "<slug>, "
                               "at most " + str(CHANGE_NAME_MAX) + " characters of lowercase letters, digits and hyphens"]
        path = self.cwd / change
        if path.is_symlink() or not path.resolve().is_relative_to(self.cwd.resolve() / OPENSPEC_CHANGES):
            return problems + ["change_dir " + change + " is a symlink or leads outside " + OPENSPEC_CHANGES]
        if change + "**" not in affected:
            problems.append("affected_paths must list " + change + "**")
        if len(mine) == 1 and found[1] != mine[0]:
            problems.append("The branch already has the active change " + OPENSPEC_CHANGES + mine[0] + "/ of this "
                            "issue: continue it, do not open a second one")
        return problems

    def reuse_spec(self, run_id: str) -> dict[str, Any]:
        """A continuation run takes the approved specification of an earlier run, without the specification agent.
        Everything is checked; any failure stops the run with its reason, before an agent writes a specification.
        1. The earlier run has a state document in this project (state is per project): its context and its
           approved_spec_digest. Its approved-spec.json, read through Archon, must match that digest: exactly what
           the owner or the gate approved.
        2. The current policy and spec file accept it: the specification gate runs on it again.
        3. The earlier approval must cover every reason the gate gives now. The owner approved the earlier reasons;
           a new reason needs a new decision, so the run stops and the owner starts it without reuse_spec.
        The reuse is the approval: it opens no wait. The loop starts with this specification, PASS."""
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", run_id) or run_id == self.order_id:
            raise ValueError("reuse_spec must be the ID of an earlier run, not of this run")

        def fail(why: str) -> ValueError:
            return ValueError("reuse_spec " + run_id + " refused: " + why + ". Start the run without reuse_spec "
                              "to get a new specification")
        earlier = self.earlier_state(run_id).get()[1]
        if not isinstance(earlier.get("context"), dict) or earlier["context"].get("order_id") != run_id:
            raise fail("this project has no state of a run with that ID")
        digest = earlier.get("approved_spec_digest")
        if not digest:
            raise fail("that run never approved a specification")
        try:
            approved = json.loads(self.earlier_artifact(run_id, "approved-spec.json"))
        except ValueError as exc:
            raise fail(str(exc))
        if not isinstance(approved, dict) or sha(approved) != digest:
            raise fail("its approved-spec.json does not match the approved_spec_digest in its run state")
        provenance = earlier.get("approval") or {}
        if provenance.get("by") not in ("owner", "gate"):
            raise fail("its run state does not say who approved the specification")
        if not isinstance(approved.get("requirements"), list) or not isinstance(approved.get("affected_paths"), list):
            raise fail("its approved specification is malformed")
        report = {key: approved.get(key) for key in ("title", "commit_message", "summary", "requirements",
                                                    "affected_paths", "dependencies", "decisions", "trailers",
                                                    "change_dir")}
        for entry in approved.get("path_approvals") or []:
            paths = entry.get("paths") if isinstance(entry, dict) else None
            if not isinstance(paths, list) or overlapping([str(p) for p in paths], self.policy().get("protected_paths", [])):
                raise fail("paths the owner approved later are malformed or protected in the current policy")
        owner_texts = [str(approved.get("owner_decision") or ""), *map(str, approved.get("owner_answers") or [])]
        leaks = leakguard.scan_text("\n".join(owner_texts), self.terms(), leakguard.OUTBOUND_CODES,
                                   self.allow(), self.literals())
        if leaks:
            raise fail("the owner's approval text fails the leak filter now (" + ", ".join(leaks) + ")")
        check = self.spec_check({"report": {**report, "status": "READY", "questions": []}})
        if check["status"] != "READY":
            raise fail("the current policy or spec file does not accept it: " + "; ".join(check["problems"])[:600])
        extras = ("owner_decision", "owner_answers", "path_approvals", "baseline_failing_allowed")
        if self.read("spec.json") != {k: v for k, v in approved.items() if k not in extras}:
            raise fail("the current policy derives other safety or radio settings for it")
        spec_check = earlier.get("spec_check") if isinstance(earlier.get("spec_check"), dict) else {}
        # The PR-carry reason belongs to this run's target_ref, which the owner chose together with reuse_spec.
        new = [r for r in check["reasons"] if r != check["carried_reason"] and r not in (spec_check.get("reasons") or [])]
        if new:
            raise fail("the earlier approval does not cover: " + "; ".join(new)[:600])
        self.save("approved-spec.json", approved)
        note = ("Reused the approved specification of run " + run_id + " (approved by " + provenance["by"] + "). The "
                "specification agent did not run. The current policy accepted it again, and the earlier approval "
                "covers every reason for owner approval.")
        with (self.artifacts / SPEC_DETAIL).open("a", encoding="utf-8") as handle:
            handle.write("\n" + note + "\n")
        self.update(stage="APPROVED", approved_spec_digest=digest, approval={**provenance, "reused_from": run_id})
        mine = self.state.get()[1]["spec_check"]
        result = {"status": "PASS", "specify": False, "round": mine["round"], "brief": "",
                  "reason": "Approved by " + provenance["by"] + " in run " + run_id + "; specification reused"}
        self.update(spec_decision={"for": [mine["round"], mine["digest"]], "result": result})
        return result

    def earlier_state(self, run_id: str) -> Any:
        return NativeState(self.cwd, run_id)

    def earlier_artifact(self, run_id: str, name: str) -> str:
        """An artifact of another run, as Archon prints it (Archon finds the run's artifacts directory)."""
        found = execute([*NativeState(self.cwd, run_id).command, "workflow", "artifacts", run_id, name], self.cwd, 60)
        if found["exit_code"] != 0 or not found["stdout"].strip():
            # Archon 0.19 removes the artifacts of runs that ended more than retention.days ago (default 14).
            raise ValueError("Archon cannot read " + name + " of that run (Archon removes the files of runs that ended "
                             "more than retention.days ago, 14 by default): "
                             + (found["stderr"] or found["stdout"])[:200].strip())
        return found["stdout"]

    def approve(self, data: dict[str, Any]) -> dict[str, Any]:
        """The first node of each specification iteration. Without a checked specification it opens round 1.
        Otherwise it decides about the previous round from its check (in state) and the owner's answer at the wait
        (data["decision"], empty when the owner was not asked): PASS, REJECTED or STOPPED end the loop, REWORK opens
        the next round with a brief. Running it again for the same specification (a resume) returns the same result."""
        _, state = self.state.get()
        check = state.get("spec_check")
        if not check:
            self.update(spec_round=1)
            return {"status": "SPECIFY", "specify": True, "round": 1, "brief": "none: this is the first specification",
                    "reason": ""}
        earlier = state.get("spec_decision") or {}
        key = [check.get("round"), check.get("digest")]
        if earlier.get("for") == key:
            return earlier["result"]  # a resume decides the same round again: same result
        # The owner's answer counts only when this round's check asked the owner. A wait skipped in the previous
        # iteration must not pass on an older answer.
        decided = self.decide_spec(check, data.get("decision") if check.get("owner") else None)
        number = self.state.get()[1].get("spec_round", 1)
        result = {"status": decided["status"], "specify": decided["status"] == "REWORK", "round": number,
                  "reason": decided.get("reason", ""), "brief": "" if decided["status"] != "REWORK" else json.dumps(
                      {"round": number, "of": SPEC_REWORKS + 1, "previous_specification": str(self.artifacts / "spec.json"),
                       **(self.state.get()[1].get("spec_rework") or {})}, ensure_ascii=False)}
        self.update(spec_decision={"for": key, "result": result})
        return result

    def spec_result(self, data: dict[str, Any]) -> dict[str, Any]:
        """The decision of the last specification round, from state: the route after the specification loop."""
        result = (self.state.get()[1].get("spec_decision") or {}).get("result") or {}
        if result.get("status") == "PASS":
            self.approved()  # the approved specification still matches its digest
        status = result.get("status") if result.get("status") in ("PASS", "REJECTED", "STOPPED") else "STOPPED"
        if status != "PASS":
            self.remove_seed()  # a stopped run is cancelled and skips finish
            self.remove_denials()
        self.notice("specification", {"PASS": "Specification approved", "REJECTED": "Specification rejected by the owner",
                                      "STOPPED": "Stopped at the specification"}[status],
                    stage="specification", status=status.lower())
        out = {"status": status, "reason": result.get("reason") or "The specification loop ended without a decision"}
        # A run stopped here is cancelled and never reaches result: it records its run here.
        return out if status == "PASS" else {**out, **metric_output("rcf-deliver", status, {"rcf.deliver_runs": 1})}

    def decide_spec(self, check: dict[str, Any], decision: Any) -> dict[str, Any]:
        """Decides after a specification round: PASS (approved), REWORK (another specification round), REJECTED or
        STOPPED. A rework gets the gate's problems, the owner's answers or the owner's feedback."""
        spec = self.read("spec.json")
        _, state = self.state.get()
        if isinstance(decision, str):
            try:
                decision = json.loads(decision) if decision.strip() else None
            except ValueError:
                decision = None
        if sha(spec) != state.get("spec_digest"):
            raise ValueError("Specification changed after its check")
        answer = decision if isinstance(decision, dict) else {}
        text = str(answer.get("text") or "").strip()
        approved_by_owner = answer.get("decision") == "approve"
        problems, questions = check.get("problems", []), check.get("questions", [])

        kept_texts = list(state.get("owner_texts") or [])

        def rework(feedback: dict[str, Any], why: str, texts: list[str] | None = None) -> dict[str, Any]:
            """texts: the owner texts to keep for the approved specification; by default the earlier ones plus this
            round's answer or feedback."""
            if state.get("spec_round", 1) > SPEC_REWORKS:
                return {"status": "STOPPED", "reason": "Rework limit reached: " + why}
            if texts is None:
                texts = kept_texts + ([text] if text and ("owner_answers" in feedback or "owner_feedback" in feedback) else [])
            self.update(spec_round=state.get("spec_round", 1) + 1, spec_rework=feedback, owner_texts=texts)
            return {"status": "REWORK", "reason": why}

        if len(text) > OWNER_TEXT_MAX:
            # A cut answer reads as a complete one: the agent would guess the rest. Ask the owner again.
            refused = ("Your last text was not used: it has " + str(len(text)) + " characters, at most "
                       + str(OWNER_TEXT_MAX) + " are accepted. Send a shorter text.")
            return rework({"owner_text_refused": refused, "keep": "Return the same specification unchanged: the "
                           "owner's text was too long and the owner is asked again"},
                          "the owner's text is longer than " + str(OWNER_TEXT_MAX) + " characters")

        if check.get("status") != "READY":
            if questions and not text:
                return {"status": "STOPPED", "reason": "The specification has open questions and the owner gave no answers"}
            if questions or not answer:
                return rework({"problems": problems, "questions": questions, "owner_answers": text},
                              "the owner answered the questions" if questions else "the gate found problems")
            return {"status": "STOPPED", "reason": "Stopped at the specification: " + "; ".join(problems)[:600]}
        owner_path = bool(check.get("approval_required"))
        if owner_path and not approved_by_owner:
            if text:
                return rework({"owner_feedback": text}, "the owner asked for changes")
            return {"status": "REJECTED", "reason": "Specification rejected by the owner"}
        # The owner's texts settle the specification's decisions, so they become part of the approved specification
        # (and its digest), where the implementer and QA read them, whichever way it is approved. The leak filter
        # withholds them like any other text; then the owner is asked again, with the reason codes.
        def scan(t: str) -> list[str]:
            return leakguard.scan_text(t, self.terms(), leakguard.OUTBOUND_CODES, self.allow(), self.literals())
        scanned = [scan(t) for t in kept_texts]
        usable = [t for t, found in zip(kept_texts, scanned) if not found]
        last = scan(text) if owner_path else []
        leaks = sorted({c for found in scanned for c in found} | set(last))
        if leaks and not owner_path:
            # Nothing asks the owner on this path, so a rework would approve the next round without the text.
            return {"status": "STOPPED", "reason": "An earlier owner text was withheld by the leak filter ("
                    + ", ".join(leaks) + ") and the specification needs no owner approval, so no one can send it again"}
        if leaks:
            earlier = len(usable) < len(kept_texts)
            who = ("An earlier answer" + (" and your last text were" if last else " was") if earlier
                   else "Your last text was")
            # A withheld text is not used: only the clean earlier texts stay for the next approval.
            return rework({"withheld_owner_text": leaks, "owner_text_refused": who + " not used: the leak filter "
                           "withheld it (" + ", ".join(leaks) + "). Send it again without that content.",
                           "keep": "Return the same specification unchanged: the "
                           "owner's text failed the leak filter and the owner is asked again"},
                          "the owner's text failed the leak filter (" + ", ".join(leaks) + ")", usable)
        if kept_texts:
            spec = {**spec, "owner_answers": kept_texts}
        if owner_path:
            if text:
                spec = {**spec, "owner_decision": text}
            provenance = {"by": "owner", "text": text}
        else:
            provenance = {"by": "gate", "reason": "No owner decision needed"}
        self.save("approved-spec.json", spec)
        self.update(stage="APPROVED", approved_spec_digest=sha(spec), approval=provenance)
        return {"status": "PASS", "reason": "Approved by " + provenance["by"]}

    # -- rounds
    def round_start(self, data: dict[str, Any]) -> dict[str, Any]:
        """Open the next round: budget, merge of the latest target, and the brief for the implementer."""
        self.approved()
        self.restore_seed(self.context())  # every round reads the seed as recorded at init
        decided = self.decide_paths(data.get("decision"))
        if decided:
            return decided
        revision, state = self.state.get()
        last = state.get("verdict") or {}
        # A round that failed before its verdict (a provider limit, then Archon resumed the run from the loop) is
        # opened again under its own number: it was never judged, so it uses no round budget.
        number = state.get("round", 0) + (0 if state.get("round", 0) > last.get("round", 0) else 1)
        # What the first start of this round recorded, when the round is opened again. That start already passed the
        # budget and counted the round, so this one checks no budget and counts nothing.
        opened = state.get("round_base") or {}
        reopened = opened.get("round") == number
        approval = opened.get("approval") if reopened else state.get("path_round")
        answer = (opened.get("answer") if reopened else state.get("path_answer")) or {}
        limit, retries = self.policy().get("max_rounds", 4), state.get("qa_retries", 0)
        # A sync round is bounded by SYNC_ROUNDS in the verdict; it does not use up max_rounds or max_qa_retries.
        if not reopened and not last.get("target_moved") and not approval and not last.get("review_repair") and (
                last.get("qa_retry") and retries >= self.policy().get("max_qa_retries", 2)
                or not last.get("qa_retry") and number - 1 - rounds_outside_max_rounds(state) >= limit):
            return {"allowed": False, "round": number, "implement": False, "reason": "Round limit exhausted",
                    "model": state.get("model")}
        # Edits that a failed attempt at this round left in the checkout. They are an implementer's work, never the
        # round base: the gates that undo an edit must still undo them.
        leftover = reopened and bool(changed(self.cwd))
        handoff = self.handoff_record({**state, "round": number}) if leftover else {}
        if handoff:
            # The failed attempt got past the handoff, so opus may have worked. Its edits outside safety paths go
            # back to the version sonnet left; otherwise the next handoff would record them as sonnet's.
            self.back_to_handoff(handoff, self.policy().get("safety_paths", []), [])
        merge = self.sync()
        # The version of each file before the implementers work: with an open merge, that is the merge result, not
        # HEAD. Gates that undo an implementer's edit restore to it, so the target's changes stay in the candidate.
        # A round that starts again with leftover edits keeps the base of its first start (sync() merges nothing
        # into a checkout with changes). A file the failed attempt created is not in that base; its base is HEAD.
        base, modes = (opened["files"], opened.get("modes") or {}) if leftover else self.snapshot()
        # The target tip this round's candidate has merged: what "unchanged" in a QA test refers to. A round that
        # merges nothing new (DEFERRED, an open merge) keeps the earlier one.
        earlier_reference = state.get("reference_commit")
        reference = merge.get("target_sha") or earlier_reference
        moved = bool(earlier_reference) and earlier_reference != reference or bool(
            reopened and opened.get("reference_moved"))
        state.update(round=number, stage="IMPLEMENTING", sync=merge, reference_commit=reference,
                     round_base={"round": number, "files": base, "modes": modes, "approval": approval, "answer": answer,
                                  "reference_moved": moved})
        # The owner's text comes first and is never cut: it settles what the blocked implementer asked.
        brief = {**({"owner_answer": answer["text"]} if answer.get("text") else {}),
                 **({"reference_commit": reference,
                     "reference_moved": moved} if reference else {}),
                 "round": number, "of": limit, "conflicts": merge.get("conflicts", []),
                 # Checks that failed before the run's first change (named in the issue, or baseline=continue).
                 **({"baseline_failing": (state.get("baseline") or {}).get("failing")}
                    if (state.get("baseline") or {}).get("failing") else {}),
                 # QA tests that passed in an earlier round count again: carried on the same commit, run again by the
                 # gate on a new one. QA writes tests for every other requirement.
                 "qa_earlier_tests": [{"id": x["id"], "requirement_ids": x["requirement_ids"]}
                                      for x in (state.get("qa_passed") or {}).get("tests", [])],
                 "commit_rejected": merge.get("commit_rejected") or last.get("commit_rejected"),
                 # Trailers the last checkpoint did not add, with the reason (issue #188).
                 "trailers_refused": (state.get("checkpoint") or {}).get("trailers_refused") or [],
                 # qa_failures comes last: the brief is cut at its size limit, and the output tails matter least.
                 "previous": {k: last.get(k) for k in ("reason", "failing_checks", "failing_tests", "uncovered",
                              "reverted", "outside_scope", "leaks", "qa_defects", "qa_problems", "implementer_notes",
                              "review_findings", "qa_failures")} if last else None}
        if approval:
            # The owner approved extra paths. Files a round already changed: validate the same work again (the
            # implementer only resolves merge conflicts). Paths a blocked implementer needed: it works now. Either way
            # the round does not use up max_rounds.
            implement = (approval in ("blocked", "review") or bool(merge.get("conflicts"))
                         or merge.get("status") == "REJECTED")
            counter = "path_rounds"
            if answer.get("paths"):
                brief["paths_approved"] = answer["paths"]
        elif last.get("target_moved"):
            # The candidate was ready, then the target advanced: merge it and validate again. The implementer works
            # only when the merge has conflicts, or when the previous verdict lists files outside the scope: only it
            # can revert them or ask for them (issue #175).
            implement = (bool(merge.get("conflicts")) or merge.get("status") == "REJECTED"
                         or bool(last.get("outside_scope")))
            counter = "sync_rounds"
        elif last.get("review_repair"):
            # The code review kept blocking findings: max_review_rounds bounds these rounds, in the verdict.
            implement, counter = True, "review_rounds"
        else:
            # Only QA's own tests were wrong: run QA again, not the implementer. A target merged without conflicts
            # changes nothing for the implementer either (issue #171); QA tests the new commit. The exception: the
            # previous verdict lists files outside the scope. Only the implementer can revert them or explain that it
            # needs them, so it runs. The round is still a QA retry and uses no max_rounds.
            retry = (bool(last.get("qa_retry")) and not merge.get("conflicts")
                     and merge.get("status") in ("CURRENT", "MERGED"))
            implement = not retry or bool(last.get("outside_scope"))
            counter = "qa_retries" if retry else None
        if counter and not reopened:
            state.update({counter: state.get(counter, 0) + 1, "path_round": None, "path_answer": None})
        self.put_state(revision, state)
        self.save("rounds/" + str(number) + "/brief.json", brief)
        return {"allowed": True, "round": number, "model": "sonnet", "implement": implement,
                "safety": bool(self.approved().get("safety")),
                "radio": bool(self.approved().get("radio_checks")),
                "reask": False,
                "brief": json.dumps(brief, ensure_ascii=False)[:12000 + len(json.dumps(answer.get("text") or "", ensure_ascii=False))]}

    def decide_paths(self, decision: Any) -> dict[str, Any] | None:
        """The owner's answer to the question of the previous round: paths outside the approved scope, or a blocked
        implementer, or both, or review findings kept at the review limit. Approval adds the paths to the approved specification (its digest in the run state
        changes with it) and opens a round that does not count against max_rounds. For a blocked implementer or the
        review limit, the approval text goes to the next round's brief, after the leak filter; a text that is too long or that the
        filter withholds is refused and the owner is asked again, as is an approval without text of a question that
        needs no paths. Anything else ends the run here. None when no
        question is open."""
        revision, state = self.state.get()
        pending = state.get("pending_paths")
        if not pending:
            return None
        if isinstance(decision, str):
            try:
                decision = json.loads(decision) if decision.strip() else None
            except ValueError:
                decision = None
        approved = isinstance(decision, dict) and decision.get("decision") == "approve"
        text = str(decision.get("text") or "").strip() if approved and pending["kind"] in ("blocked", "review") else ""
        problem = ""
        if approved and pending["kind"] == "blocked" and not pending["paths"] and not text:
            # A question without paths: a plain retry repeats the same question (issue #162), so it needs an answer.
            problem = ("the implementer asked a question, and an approval without text does not answer it. Approve with "
                       "the answer or decision as text, or reject to stop the run")
        elif len(text) > OWNER_TEXT_MAX:
            problem = ("it has " + str(len(text)) + " characters, at most " + str(OWNER_TEXT_MAX)
                       + " are accepted. Send a shorter text")
        elif text:
            leaks = leakguard.scan_text(text, self.terms(), leakguard.OUTBOUND_CODES, self.allow(), self.literals())
            if leaks:
                problem = "the leak filter withheld it (" + ", ".join(leaks) + "). Send it again without that content"
        if problem and state.get("answer_refusals", 0) < ANSWER_REFUSALS:
            # A cut answer reads as a complete one, so the text is never cut: the owner is asked again.
            pending = {**pending, "refused": "Your last text was not used: " + problem + "."}
            state.update(pending_paths=pending, answer_refusals=state.get("answer_refusals", 0) + 1)
            self.put_state(revision, state)
            return {"allowed": True, "round": state.get("round", 0), "implement": False, "reask": True,
                    "model": state.get("model"), "reason": pending["refused"], "brief": ""}
        state["pending_paths"] = None
        if problem or not approved:
            state.update(stage="ESCALATED")
            self.put_state(revision, state)
            what = ", ".join(pending["paths"][:10])
            if problem:
                reason = "The owner's text was refused " + str(ANSWER_REFUSALS) + " times: " + problem
            elif pending["kind"] == "review":
                reason = "The owner did not approve another round for the kept code review findings"
            elif what:
                reason = "The owner did not approve the paths outside affected_paths: " + what
            else:
                reason = ("The implementer was blocked and the owner did not approve another round: "
                          + str(pending.get("why") or "")[:300])
            return {"allowed": False, "round": state.get("round", 0) + 1, "implement": False,
                    "model": state.get("model"), "reason": reason}
        previous = self.approved()
        if pending["paths"]:
            spec = self.approved()
            spec = {**spec, "affected_paths": sorted(set(spec.get("affected_paths", [])) | set(pending["paths"])),
                    "path_approvals": [*(spec.get("path_approvals") or []), {"round": pending["round"], "paths": pending["paths"]}]}
            self.save("approved-spec.json", spec)
            state.update(approved_spec_digest=sha(spec),
                         path_approvals=[*(state.get("path_approvals") or []), pending])
        if pending["kind"] == "blocked":
            state.update(blocked_answers=state.get("blocked_answers", 0) + 1)
        state.update(path_round=pending["kind"], path_answer={"text": text, "paths": pending["paths"]})
        try:
            self.put_state(revision, state)
        except BaseException:
            # The state still holds the old digest and the open request. Put the old specification back: the file
            # and the digest stay a pair, and the next start asks the same question again.
            if pending["paths"]:
                self.save("approved-spec.json", previous)
            raise
        return None

    def target(self) -> tuple[str, str]:
        context, policy = self.context(), self.policy()
        ref = context.get("target_ref")
        remote = policy.get("target_remote", "origin")
        if (context.get("pr_base") or {}).get("carried"):
            # The run built on a branch that exists only here, and its PR goes to target_branch: the candidate must
            # contain that branch's current state. The local branch was only the starting point (init reset to it).
            ref = None
        main = policy.get("target_branch", "main")
        tracking = "refs/remotes/" + remote + "/" + main
        found = None
        if ref and ref.startswith("refs/heads/"):
            found = ref
        elif ref:
            branch = ref.removeprefix("refs/remotes/" + remote + "/")
            found = ref if self.fetch_branch(remote, branch, ref)["exit_code"] == 0 else None
        self.fetch_branch(remote, main, tracking, check=True)
        main_tip = git(self.cwd, "rev-parse", "--verify", tracking + "^{commit}")
        if found:
            tip = git(self.cwd, "rev-parse", "--verify", found + "^{commit}")
            # A branch whose tip is in the target branch was merged (or has nothing of its own): the run continues
            # on the target branch, as when a merged branch is deleted. A repository that keeps merged branches would
            # otherwise get a PR to a branch that was already merged. A squash or rebase merge puts new commits on the
            # target branch: for a stack parent the forge's record of its PR decides (merged_stack_parent).
            if (execute(["git", "merge-base", "--is-ancestor", tip, main_tip], self.cwd)["exit_code"] != 0
                    and not self.merged_stack_parent(tracking)[0]):
                return found, tip
            return tracking, main_tip
        if ref:
            self.parent_merged(ref, branch, tracking)
        return tracking, main_tip

    def parent_merged(self, ref: str, branch: str, main: str) -> None:
        """The branch this run builds on (a stack parent or a published target_ref) is gone from the remote. When its
        PR was merged, its commits are in the target branch and the run continues there. Otherwise the candidate
        would carry them to the target branch without the owner's approval: stop. Its commits are the commit the run
        started from and, while the local ref exists, the last commit fetched from it. A stack parent whose PR the
        forge reports merged, with any merge method, counts as merged too (merged_stack_parent)."""
        policy = self.policy()
        if all(execute(["git", "merge-base", "--is-ancestor", c, main], self.cwd)["exit_code"] == 0
               for c in self.parent_commits(ref)):
            return
        merged, unconfirmed = self.merged_stack_parent(main)
        if not merged:
            remote = policy.get("target_remote", "origin")
            raise ValueError("The branch " + branch + " that this run builds on is no longer on " + remote
                             + ", and its commits are not in " + policy.get("target_branch", "main")
                             + (" (" + unconfirmed + ")" if unconfirmed else "") + ". Nothing was "
                             "pushed. Restore the branch on " + remote + " and resume this run, or start a new run "
                             "with target_ref set to this run's branch")

    def parent_commits(self, ref: str) -> list[str]:
        """The commits of the branch this run builds on that the run has: the commit it started from and, while the
        local ref exists, the last commit fetched from it."""
        last = execute(["git", "rev-parse", "--verify", "--quiet", ref + "^{commit}"], self.cwd)
        return [self.context()["base_sha"]] + ([last["stdout"].strip()] if last["exit_code"] == 0 else [])

    def merged_stack_parent(self, main: str) -> tuple[bool, str]:
        """Whether the forge reports the PR of this run's stack parent merged into the target branch, with any merge
        method, and otherwise why that was not confirmed. Only a STACKED run names a parent PR. The answer must match
        the parent: its number, base and head branch, a head revision that holds the parent commits this run has, and
        a merge commit in the target branch (main, already fetched). A failed call, an unreadable answer, one that
        does not match, or a head revision this checkout never fetched is not merged. A confirmed answer is kept in
        parent_head, and in the run state once this action writes it (put_state)."""
        parent, target_branch = self.context().get("stack_parent") or {}, self.policy().get("target_branch", "main")
        if parent.get("status") != "STACKED":
            return False, ""
        self.parent_head = self.parent_head or self.state.get()[1].get("merged_parent_head")
        if self.parent_head:
            return True, ""
        number = str(parent["number"])
        pr, problem = self.cached("stack parent pr", lambda: read_pr(
            self.cwd, str(parent.get("url")), "number,state,baseRefName,headRefName,headRefOid,mergeCommit"))
        if pr is None:
            return False, "the forge's record of PR #" + number + " could not be read: " + problem
        head, merged = pr.get("headRefOid"), pr.get("mergeCommit")
        merge = merged.get("oid") if isinstance(merged, dict) else None
        sha = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
        if not (pr.get("number") == parent["number"] and pr.get("state") == "MERGED"
                and pr.get("baseRefName") == target_branch and pr.get("headRefName") == parent["branch"]
                and isinstance(head, str) and sha.fullmatch(head) and isinstance(merge, str) and sha.fullmatch(merge)):
            return False, "the forge does not report PR #" + number + " merged into " + target_branch
        def within(commit: str, tip: str) -> bool:
            return execute(["git", "merge-base", "--is-ancestor", commit, tip], self.cwd)["exit_code"] == 0
        if not all(within(c, head) for c in self.parent_commits(parent["ref"])):
            return False, "the merged head of PR #" + number + " is not in this checkout or lacks this run's commits"
        if not within(merge, main):
            return False, "the merge commit of PR #" + number + " is not in " + target_branch
        self.parent_head = head
        return True, ""

    def sync(self) -> dict[str, Any]:
        """Merge the latest target into the candidate (never a rebase). Conflicts go to the implementer."""
        if self.merging():
            # An open merge from an earlier round. A file staged with its markers is no longer unmerged for git,
            # so name every file that still has markers.
            marked = [n for n in changed(self.cwd) if (self.cwd / n).is_file() and self.has_markers(n)]
            return {"status": "CONFLICT", "conflicts": sorted(set(self.conflicts()) | set(marked))}
        if changed(self.cwd):
            # Work of a round whose commit a project hook rejected. The target is merged after that work is
            # committed: a ready round with a target that advanced gets a sync round.
            return {"status": "DEFERRED", "conflicts": []}
        ref, target = self.target()
        if execute(["git", "merge-base", "--is-ancestor", target, "HEAD"], self.cwd)["exit_code"] == 0:
            return {"status": "CURRENT", "target_ref": ref, "target_sha": target}
        # The target's .gitattributes decide how files merge (for example a decision log marked merge=union), also on
        # a branch cut before the project added them. own_files and refresh.py merge the same way.
        merged = execute(["git", "--attr-source=" + target, "-c", "rerere.enabled=true", "merge", "--no-ff", "--no-commit",
                          target], self.cwd)
        if merged["exit_code"] != 0 and not self.merging():
            raise ValueError("Merging the target failed: " + merged["stderr"][:300])
        conflicts = self.conflicts()
        if not conflicts:
            try:
                self.signed_commit("chore: merge " + ref.split("/")[-1] + " into the candidate")
            except CommitRejected as exc:
                # The merge stays open. The implementer gets the hook's message and the checkpoint commits the merge.
                return {"status": "REJECTED", "target_ref": ref, "target_sha": target, "conflicts": [],
                        "commit_rejected": self.hook_message(exc.output)}
        return {"status": "CONFLICT" if conflicts else "MERGED", "target_ref": ref, "target_sha": target,
                "conflicts": conflicts}

    def merging(self) -> bool:
        return Path(git(self.cwd, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD")).exists()

    def conflicts(self) -> list[str]:
        return [x for x in git(self.cwd, "diff", "--name-only", "--diff-filter=U").splitlines() if x]

    def signed_commit(self, message: str) -> str:
        """Commit with the automation identity. A signature proves who committed, not that anyone approved."""
        identity = read_identity(os.environ["FACTORY_SIGNING_CONFIG"])
        key = Path(identity["private_key"]).expanduser().resolve()
        public = self.context()["identity_public"]
        if identity["name"] != public["name"] or identity["email"] != public["email"]:
            raise ValueError("Automation identity changed after preflight")
        if key.stat().st_mode & 0o777 != 0o600:
            raise ValueError("Automation key permissions changed")
        self.release_agent_settings()
        before = self.head()
        who = ["-c", "user.name=" + identity["name"], "-c", "user.email=" + identity["email"]]
        # The project's hooks run in this first commit, which is not signed and cannot read the key or the secrets of
        # the factory. The signature is added to that commit afterwards, by git without hooks and with the full environment.
        # The hooks do not get the deny lists either. DIFF_FILTERED tells them the factory's leak filter has already
        # checked every change of the implementer against those lists, so a project hook can skip its own check.
        made = execute(["git", *who, "-c", "commit.gpgsign=false", "commit", "-m", message], self.cwd,
                       env={DIFF_FILTERED: "1"}, isolate=not self.policy().get("allow_device_access", False), hooks=True,
                       secrets=secrets_for(self.policy()))
        commit = self.head()
        if made["exit_code"] != 0:
            output = made["stdout"] + made["stderr"]
            # git runs the hooks before it writes and signs the commit. A failure with a hook installed, no commit
            # and no signing error is the hook's rejection; anything else is a gate error.
            if commit == before and self.commit_hooks() and not re.search(r"failed to (sign|write commit object)", output):
                raise CommitRejected(output)
            raise ValueError("git commit failed: " + made["stderr"].strip()[:500])
        signed = execute(["git", *who, "-c", "gpg.format=ssh", "-c", "gpg.ssh.program=ssh-keygen", "-c", "user.signingkey=" + str(key),
                          "commit", "--amend", "--no-edit", "--no-verify", "-S"], self.cwd)
        if signed["exit_code"] != 0:
            execute(["git", "reset", "--soft", before], self.cwd)  # leave no unsigned commit of the gate behind
            raise ValueError("git commit failed: " + signed["stderr"].strip()[:500])
        commit = self.head()
        if execute(["git", "-c", "gpg.ssh.allowedSignersFile=" + public["allowed_signers"], "verify-commit", commit],
                   self.cwd)["exit_code"] != 0:
            raise ValueError("The automation commit " + commit[:12] + " does not verify against the allowed signers")
        return commit

    def clear_sandbox_leftovers(self) -> list[str]:
        """Remove what the agents' sandbox leaves where they ran commands: a `.claude` folder that holds nothing but
        empty `.cc-writes` folders. git never commits an empty folder, but the project's commands see it, so a check
        could fail on the checkout and pass on the commit. Only empty folders go (rmdir), never a link, a file or a
        folder git tracks a file in. Returns the removed `.claude` folders, relative. The agents' settings leave the
        index first (release_agent_settings)."""
        self.release_agent_settings()
        removed = []
        for root, dirs, _ in os.walk(self.cwd):
            if ".git" in dirs:
                dirs.remove(".git")
            if ".claude" not in dirs:
                continue
            dirs.remove(".claude")
            folder = Path(root) / ".claude"
            if folder.is_symlink():
                continue
            entries = list(folder.iterdir())
            if not entries or any(e.name != ".cc-writes" or e.is_symlink() or not e.is_dir() or any(e.iterdir())
                                  for e in entries):
                continue
            relative = str(folder.relative_to(self.cwd))
            if git(self.cwd, "ls-files", "--", relative):
                continue
            for entry in entries:
                entry.rmdir()
            folder.rmdir()
            removed.append(relative)
        return sorted(removed)

    def release_agent_settings(self) -> None:
        """An agent can stage the ignored settings files or the skill copy (git add -f). Take them out of the index
        again, so no commit carries them and no gate counts them as a change. Only when the gate wrote them and HEAD
        does not have them."""
        names = [AGENT_SETTINGS, AGENT_IGNORE, *git(self.cwd, "ls-files", "-z", "--", AGENT_SKILL_DIR).split("\0")]
        staged = [n for n in names if n and git(self.cwd, "ls-files", "--", n)
                  and execute(["git", "cat-file", "-e", "HEAD:" + n], self.cwd)["exit_code"] != 0]
        if staged and agent_settings_ours(self.cwd):
            git(self.cwd, "rm", "--cached", "-q", "--", *staged)

    def commit_hooks(self) -> list[str]:
        found = execute(["git", "rev-parse", "--path-format=absolute", "--git-path", "hooks"], self.cwd, hooks=True)
        hooks = Path(found["stdout"].strip())  # with hooks enabled: the project's hooks path, not the gate's
        return [name for name in HOOK_NAMES if os.access(hooks / name, os.X_OK)]

    def hook_message(self, output: str) -> dict[str, Any]:
        """What the implementer learns from a rejecting hook: its output with the checkout path masked, cut to a
        sane size. Output that fails the leak filter is withheld as a whole; only the reason codes go on."""
        text = output.replace(str(self.cwd), ".").strip()
        codes = leakguard.scan_text(text, self.terms(), leakguard.DIFF_CODES, literals=self.literals())
        return {"message": "" if codes else tail(text, 2000), "withheld": codes}

    def unverified(self, target: str) -> list[str]:
        """The run's own commits without a good signature of the automation key. Own means: made after the run's
        base (base_sha) and not part of the target. That includes the run's merge commits. Commits of the target,
        of a stack parent or of a carried branch are older than the base or come from the target; they are not judged.
        Nor are those of a stack parent merged by squash or rebase (parent_head)."""
        public = self.context()["identity_public"]
        fingerprint = key_fingerprint(public["public_key"])
        return unsigned_commits(self.cwd, public["allowed_signers"], fingerprint,
                                "HEAD", "^" + self.context()["base_sha"], "^" + target, *self.not_parent())

    def checkpoint(self, data: dict[str, Any]) -> dict[str, Any]:
        """After the implementer: enforce boundaries, commit signed, run every check at that exact commit."""
        reports = [r for r in (data.get("report"), data.get("report_opus")) if isinstance(r, dict) and r]
        report = {"status": "BLOCKED" if any(r.get("status") == "BLOCKED" for r in reports) else
                  (reports[-1].get("status") if reports else None),
                  "summary": " / ".join(str(r.get("summary", "")) for r in reports)[:2000],
                  "notes": [str(n)[:300] for r in reports for n in (r.get("notes") or [])][:10],
                  # Paths a blocked implementer needs outside the approved scope; the owner may approve them.
                  "needed_paths": sorted({str(p)[:300] for r in reports if isinstance(r.get("needed_paths"), list)
                                          for p in r["needed_paths"]})[:50]}
        policy, spec = self.policy(), self.approved()
        revision, state = self.state.get()
        number = state.get("round", 1)
        self.clear_sandbox_leftovers()
        names = changed(self.cwd)
        # Undo edits to protected paths and QA files: back to the round base, which is the merge result while a merge
        # of the target is open, so the target's own changes to these files stay in the candidate.
        base = self.base_files()
        reverted = sorted(n for n in names if (matches(n, policy.get("protected_paths", [])) or n.startswith(QA_DIR + "/"))
                          and self.differs(n, self.base_version(n, base)))
        for name in reverted:
            self.undo(name, base)
        # In a safety order opus works after sonnet and only in safety paths: every other file goes back to the
        # version sonnet left at the handoff. A sonnet edit in safety paths in an order without them is out of scope,
        # like any other, and the verdict stops the run.
        handoff = self.handoff_record({**state, "round": number})
        if handoff:
            reverted += self.back_to_handoff(handoff, policy.get("safety_paths", []), reverted)
        generated = [] if report.get("status") == "BLOCKED" else self.generate(policy, names)
        # Against the round base: with an open merge that is the merge result, so the target's own lines are not
        # judged as the implementer's, and a withheld file goes back to it, keeping the target's change in the merge.
        leaks = leakguard.scan_diff(self.round_changes(base), self.terms(), literals=self.literals())
        if leaks:
            self.keep_withheld(leaks, base, number)
            for name in sorted({x["file"] for x in leaks}):
                self.undo(name, base) if name in base else self.restore(name)
            left = [n for n in {x["file"] for x in leaks}
                    if (self.differs(n, base[n]) if n in base else n in changed(self.cwd))]
            if left:
                raise ValueError("The gate could not restore a file that the leak filter withheld; nothing was committed")
        if self.merging() and any(self.has_markers(n) for n in self.conflicts() + names if (self.cwd / n).is_file()):
            leaks_or_markers = "Conflict markers remain"
        else:
            leaks_or_markers = ""
        trailers, trailers_refused = self.commit_trailers(reports, policy, spec)
        if not leaks_or_markers:
            git(self.cwd, "add", "-A")
        # With conflict markers nothing is staged and nothing is reset: the merge stays open with its unmerged
        # paths, and the next round hands the conflict back to the implementer.
        commit, committed, rejected = self.head(), False, None
        if not leaks_or_markers and (git(self.cwd, "diff", "--cached", "--name-only") or self.merging()):
            try:
                commit, committed = self.signed_commit(spec["commit_message"] + ("" if number == 1 else " (round " + str(number) + ")")
                                                       + ("\n\n" + "\n".join(trailers) if trailers else "")), True
            except CommitRejected as exc:
                # Like a failed check. The work stays in the checkout, staged, and an open merge stays open: the next
                # round continues from it. No check runs, since there is no commit to bind its result to.
                rejected = self.hook_message(exc.output)
        # The implementer stopped and nothing was committed: the candidate is unchanged, so checks and QA would only
        # repeat. The verdict passes the implementer's reason to the next round.
        # A blocked implementer that needs paths outside the approved scope: its work so far is committed, but the
        # checks cannot pass without those paths, so none runs and the verdict asks the owner about the paths.
        needs = [p for p in report.get("needed_paths") or [] if not matches(p, spec.get("affected_paths", []))]
        blocked = report.get("status") == "BLOCKED" and not rejected and (not committed or bool(needs))
        fixtures = self.fixture_digest(policy)
        fixtures_ok = fixtures == self.context()["fixtures"]
        digests = {"policy_digest": sha(policy), "fixture_digest": sha(fixtures)}
        # A round that changed nothing at a commit whose checks all passed (a QA retry, a path approval) does not
        # run them again. Any difference, a failed earlier result or a generate command that wrote runs them all.
        earlier = None
        if (not blocked and not rejected and not leaks and not leaks_or_markers and not committed and fixtures_ok
                and all(not g["ran"] or (g["exit_code"] == 0 and not g["wrote"]) for g in generated)):
            earlier = self.reusable_checkpoint(state, policy, digests)
        reuse = earlier is not None
        before = set(changed(self.cwd))
        checks = [] if blocked or rejected or reuse else [self.run(c) for c in policy["checks"]]
        oracle = [] if blocked or rejected or reuse else [self.run_oracle_check(c) for c in oracle_checks(policy)]
        cleaned = self.remove_check_output(before)
        checks = [g for g in generated if g["ran"]] + checks  # a failed generate command fails like a check
        openspec = None
        if (self.context().get("openspec") or {}).get("present") and not blocked and not rejected:
            # The OpenSpec rules bind to this commit like a check. They are never reused from an earlier checkpoint.
            found, openspec = self.openspec_problems(spec, state.get("reference_commit") or self.context()["base_sha"])
            checks.append({"id": OPENSPEC_CHECK, "exit_code": 1 if found else 0, "timed_out": False,
                           "stdout": "\n".join("error: " + x for x in found), "stderr": "", "argv": ["(gate) openspec"]})
        failing = [c["id"] for c in checks + oracle if c["exit_code"] != 0]
        record = {"round": number, "commit": self.head(), "committed": committed, "reverted": reverted,
                  "leaks": leaks, "markers": leaks_or_markers, "fixtures_unchanged": fixtures_ok,
                  "blocked": blocked, "commit_rejected": rejected, "cleaned": cleaned, "trailers": trailers,
                  "trailers_refused": trailers_refused, **digests,
                  "generated": [{k: g[k] for k in ("id", "ran", "exit_code", "wrote", "undone")} for g in generated],
                  "report": {k: report.get(k) for k in ("status", "summary", "notes", "needed_paths")},
                  **({"openspec": openspec} if openspec is not None else {})}
        stored = []
        for c in checks + oracle:
            path = self.artifacts / "rounds" / str(number) / "checks" / (c["id"] + ".log")
            path.parent.mkdir(parents=True, exist_ok=True)
            write_command_log(path, c["argv"], c["stdout"], c["stderr"])
            stored.append({"id": c["id"], "exit_code": c["exit_code"], "timed_out": c["timed_out"], "log": str(path),
                           "oracle": c.get("oracle"), "digest": digest_lines(c["stdout"] + "\n" + c["stderr"]) if c["exit_code"] else []})
        if reuse:
            # The earlier entries as they were: same ids, exit codes and log paths. This round's own generate commands stay.
            stored += [c for c in earlier["checks"] if not c["id"].startswith(("generate-", OPENSPEC_CHECK))]
            record["reused_from"] = earlier.get("reused_from", earlier["round"])
        record["checks"] = stored
        self.save("rounds/" + str(number) + "/checkpoint.json", record)
        state.update(checkpoint={k: record[k] for k in ("round", "commit", "reverted", "fixtures_unchanged", "markers",
                                                        "policy_digest", "fixture_digest")}
                     | {"failing": failing, "leak_files": [x["file"] for x in leaks], "trailers_refused": trailers_refused})
        self.put_state(revision, state)
        return {"round": number, "commit": record["commit"], "failing": failing, "reverted": reverted,
                "leaks": len(leaks), "commit_rejected": bool(rejected),
                "qa": not blocked and not rejected and not failing and not leaks
                and not leaks_or_markers and fixtures_ok,
                "metrics": metric_records({"rcf.oracle_checks_run": len(oracle),
                                           "rcf.oracle_checks_passed": sum(c["exit_code"] == 0 for c in oracle)})}

    def reusable_checkpoint(self, state: dict[str, Any], policy: dict[str, Any], digests: dict[str, str]) -> dict[str, Any] | None:
        """The record of the run's last checkpoint when its check results still hold for this commit: it passed
        everything, ran every check, and the commit, the policy and the fixtures are the same. Otherwise None.
        Fails closed: a missing or odd record is no reason to skip a check."""
        last = state.get("checkpoint") or {}
        try:
            record = self.read("rounds/" + str(last["round"]) + "/checkpoint.json")
            ran = {c["id"] for c in record["checks"]}
            return record if (
                record["round"] == last["round"] and record["commit"] == self.head() == last.get("commit")
                and record["policy_digest"] == digests["policy_digest"] and record["fixture_digest"] == digests["fixture_digest"]
                and record["fixtures_unchanged"] is True and not record["leaks"] and not record["markers"]
                and not record["blocked"] and not record["commit_rejected"] and not last.get("failing")
                and all(c["exit_code"] == 0 and not c["timed_out"] for c in record["checks"])
                and all(c["id"] in ran for c in [*policy["checks"], *oracle_checks(policy)])) else None
        except (KeyError, TypeError, OSError, ValueError):
            return None

    def openspec_problems(self, spec: dict[str, Any], reference: str) -> tuple[list[str], dict[str, Any]]:
        """The OpenSpec rules of a project with openspec/, at HEAD, against the files this run changed since reference
        (own_files) and the IDs known without it: those of init's base and of reference (spec_index). When the PR also
        holds an earlier run's commits (a carried branch, or the run's own open PR), they count as the run's: the files
        are the PR's diff against reference, and only reference's IDs are known.
        1. No active change is left that reference does not have; the run's own change_dir always counts.
        2. Every spec_refs ID of a requirement with spec_change: true is held by a spec file that the run changed.
        3. A ["new"] requirement: a spec file that the run changed holds an ID that is not known.
        Returns the problems, which name change directories, IDs and spec paths only, and the record for the PR body:
        the archived changes (the directories under openspec/changes/archive/ that reference does not have and that hold
        a changed file, whatever their name), the IDs added, the IDs found modified, and the changed spec files that no
        requirement declares (undeclared)."""
        context, policy = self.context(), self.policy()
        change = str(spec.get("change_dir") or "")
        own = change[len(OPENSPEC_CHANGES):-1] or None
        kept = set(active_changes(self.cwd, reference)) - {own}
        problems = ["OpenSpec change " + OPENSPEC_CHANGES + name + "/ is still active: archive it"
                    for name in active_changes(self.cwd, "HEAD") if name not in kept]
        # base finds the spec file of a declared ID: init's tree and the target tree the round merged. The known IDs are
        # the ones this change did not add: a sibling run's ID that came in with the target is not this run's.
        paths = spec_paths(self.cwd, policy)
        base = {name: set(ids) for name, ids in context["spec_index"].items()}
        merged = spec_index(self.cwd, paths, policy, reference)
        for name, ids in merged.items():
            base[name] = base.get(name, set()) | set(ids)
        if (context.get("pr_base") or {}).get("carried") or (context.get("stack_parent") or {}).get("status") == "CONTINUES":
            diff = git(self.cwd, "diff", "--name-only", "--no-renames", "-z", reference + "...HEAD")
            files, known = {f for f in diff.split("\0") if f}, {i for ids in merged.values() for i in ids}
        else:
            files, known = set(self.own_files(reference)), {i for ids in base.values() for i in ids}
        now = spec_index(self.cwd, paths, policy, "HEAD")
        specs = {name for name in files if name in base or name in now or name.startswith("openspec/specs/")}
        fresh = {name for name, ids in now.items() if name in files and set(ids) - known}
        modified, declared = set(), set()
        for r in spec["requirements"]:
            if r["spec_refs"] == ["new"]:
                declared |= fresh
                if not fresh:
                    problems.append(r["id"] + " is new behaviour: the change adds no requirement ID to the spec files")
                continue
            for ref in r["spec_refs"] if r.get("spec_change") is True else []:
                held = [name for name, ids in base.items() if ref in ids]
                declared |= files & set(held)
                if files & set(held):
                    modified.add(ref)
                else:
                    problems.append(r["id"] + " changes " + ref + " (" + ", ".join(held) + "): the change does not "
                                    "modify that spec file")
        archive = OPENSPEC_CHANGES + "archive/"
        before = set(tree_dirs(self.cwd, reference, archive))
        archived = [name for name in tree_dirs(self.cwd, "HEAD", archive)
                    if name not in before and any(f.startswith(archive + name + "/") for f in files)]
        added = {i for ids in now.values() for i in ids} - known
        return problems, {"archived": archived, "added": sorted(added),
                          "modified": sorted(modified - added), "undeclared": sorted(specs - declared)}

    def generate(self, policy: dict[str, Any], names: list[str]) -> list[dict[str, Any]]:
        """Run the policy's generate commands in the checkout, without device access unless the policy allows it. A
        command runs when the round changed a file in its when_changed globs (always without them). It may write only
        its outputs: every other file it changed is put back, and a failed command keeps nothing it wrote."""
        results = []
        for item in policy.get("generate", []):
            if item.get("when_changed") and not any(matches(n, item["when_changed"]) for n in names):
                results.append({"id": "generate-" + item["id"], "ran": False, "exit_code": 0, "wrote": [], "undone": []})
                continue
            before = {n: self.blob(n) for n in changed(self.cwd)}
            result = self.run({**item, "id": "generate-" + item["id"]})
            touched = [n for n in changed(self.cwd) if before.get(n, "absent") != self.blob(n, write=False)]
            touched += [n for n in before if n not in changed(self.cwd)]  # a file the command put back to HEAD
            keep = [] if result["exit_code"] != 0 else [n for n in touched if matches(n, item["outputs"])]
            undone = sorted(n for n in set(touched) if n not in keep)
            for name in undone:
                self.put_back(name, before.get(name))
            results.append({**result, "ran": True, "wrote": sorted(keep), "undone": undone})
        return results

    def put_back(self, name: str, blob: str | None) -> None:
        """A file as it was before a generate command: its earlier content, or the index version, or no file."""
        path = self.cwd / name
        if blob:
            staged = execute(["git", "ls-files", "-s", "--", name], self.cwd)["stdout"].split()
            self.put_version(name, blob, "100755" if staged[:1] == ["100755"] else "100644")  # never writes through a link
        elif execute(["git", "ls-files", "--error-unmatch", "--", name], self.cwd)["exit_code"] == 0:
            git(self.cwd, "checkout", "--", name)
        elif path.exists() or path.is_symlink():
            path.unlink()

    def blob(self, name: str, write: bool = True) -> str | None:
        """The git blob of a file in the checkout, or None when it is missing."""
        path = self.cwd / name
        if not path.is_file() or path.is_symlink() or self.behind_link(name):
            return None
        return git(self.cwd, "hash-object", *(["-w"] if write else []), "--", name)

    def behind_link(self, name: str) -> bool:
        """Whether a directory in the name is a symbolic link. Such a path is not a file of the checkout, even when
        the link leads to the same content."""
        path = self.cwd
        for part in Path(name).parts[:-1]:
            path = path / part
            if path.is_symlink():
                return True
        return False

    @staticmethod
    def base_of(state: dict[str, Any]) -> dict[str, Any]:
        """The round base of the state's current round, or {} when it has none."""
        base = state.get("round_base") or {}
        return base if base.get("round") == state.get("round") else {}

    def round_base(self) -> dict[str, Any]:
        # Read once per action, not once per file: only round_start writes it, and put_state follows every write.
        return self.cached("round_base", lambda: self.base_of(self.state.get()[1]))

    def base_files(self) -> dict[str, Any]:
        return self.round_base().get("files", {})

    def base_version(self, name: str, base: dict[str, Any]) -> str | None:
        """The file's version before the implementers worked: the round base, else HEAD."""
        if name in base:
            return base[name]
        found = execute(["git", "rev-parse", "--verify", "-q", "HEAD:" + name], self.cwd)
        return found["stdout"].strip() if found["exit_code"] == 0 else None

    def link_blob(self, name: str, write: bool = False) -> str:
        """The git blob of a symbolic link in the checkout: its text."""
        text = os.fsencode(os.readlink(self.cwd / name))
        return subprocess.run(["git", "hash-object", *(["-w"] if write else []), "--stdin"], cwd=self.cwd, input=text,
                              capture_output=True, check=True).stdout.decode().strip()

    def snapshot(self) -> tuple[dict[str, Any], dict[str, str]]:
        """Every file that differs from HEAD, as it is in the checkout: its blob (None: no file) and its git mode. A
        link is recorded as git stores it, as its text with mode 120000."""
        files: dict[str, Any] = {}
        modes: dict[str, str] = {}
        for name in changed(self.cwd):
            if (self.cwd / name).is_symlink():
                files[name], modes[name] = self.link_blob(name, write=True), "120000"
                continue
            files[name] = self.blob(name)
            if files[name]:
                modes[name] = "100755" if (self.cwd / name).stat().st_mode & 0o100 else "100644"
        return files, modes

    def differs(self, name: str, version: str | None, mode: str | None = None) -> bool:
        """Whether a path is not the given version. A link is never a regular file's version and never "no file"
        (blob() reads it as no file). It is the version only when git stores that version as the same link."""
        if not (self.cwd / name).is_symlink():
            if self.blob(name, write=False) != version:
                return True
            # Same content: the exec bit still has to match the version's git mode.
            if version is None or not (self.cwd / name).is_file():
                return False
            return ("100755" if (self.cwd / name).stat().st_mode & 0o100 else "100644") != (mode or self.base_mode(name))
        return version is None or (mode or self.base_mode(name)) != "120000" or self.link_blob(name) != version

    def base_mode(self, name: str, recorded: dict[str, Any] | None = None) -> str:
        """The git mode of a file's version before the implementers worked: as recorded at the handoff, else in the
        round base, else at HEAD."""
        if recorded and recorded.get(name):
            return recorded[name]
        base = self.round_base()
        if name in base.get("files", {}):
            return (base.get("modes") or {}).get(name) or "100644"
        entry = execute(["git", "ls-tree", "HEAD", "--", name], self.cwd)["stdout"].split()
        return entry[0] if entry else "100644"

    def restore_path(self, name: str) -> Path:
        """Where the gate restores a file. Fails closed when the name leaves the checkout, or when a directory in the
        name is a symbolic link or not a directory. git lists no file behind a link, so such a link came after the
        name was recorded, and a write or a delete would go through it."""
        parts = Path(name).parts
        if not parts or Path(name).is_absolute() or ".." in parts:
            raise ValueError("Refusing to restore a path outside the checkout")
        path = self.cwd
        for part in parts[:-1]:
            path = path / part
            if path.is_symlink() or (os.path.lexists(path) and not path.is_dir()):
                raise ValueError("Refusing to restore " + name + ": " + "/".join(path.relative_to(self.cwd).parts)
                                 + " is not a directory of the checkout")
        return path / parts[-1]

    def put_version(self, name: str, blob: str | None, mode: str = "100644") -> None:
        """Make a path the given version: a regular file with that content and mode, or no file. The gate removes
        what is at the path (a file or a link, never what a link points to) and creates the file new, so it never
        writes through a link. It refuses a directory at the path. A version that git stores as a link (mode 120000)
        becomes that link again."""
        path = self.restore_path(name)
        if path.is_dir() and not path.is_symlink():
            raise ValueError("Refusing to restore " + name + ": a directory is in its place")
        data = b"" if blob is None else subprocess.run(["git", "cat-file", "blob", blob], cwd=self.cwd,
                                                       capture_output=True, check=True).stdout
        if os.path.lexists(path):
            path.unlink()
        if blob is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        self.restore_path(name)  # again, now that the directories exist
        if mode == "120000":
            os.symlink(os.fsdecode(data), path)
            return
        bits = 0o755 if mode == "100755" else 0o644
        # O_EXCL fails when something is at the path again, a link included.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), bits)
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            os.fchmod(out.fileno(), bits)

    def undo(self, name: str, base: dict[str, Any]) -> None:
        """Put a file back to its version before the implementers worked. A file without one is removed from the
        checkout and the index."""
        version = self.base_version(name, base)
        self.put_version(name, version, self.base_mode(name))
        if version is None:
            execute(["git", "rm", "-q", "--cached", "--ignore-unmatch", "--", name], self.cwd)

    def handoff(self, data: dict[str, Any]) -> dict[str, Any]:
        """Between the two implementers of a safety order: undo sonnet's edits in safety paths (opus does that part)
        by restoring them to the round base, so a merge's changes and conflicts stay for opus. Then record every
        other changed file as a blob, so the checkpoint can keep opus out of them."""
        policy = self.policy()
        _, state = self.state.get()
        number = state.get("round", 1)
        self.release_agent_settings()
        base = self.base_files()
        reverted = []
        for name in sorted(set(changed(self.cwd)) | set(base)):
            if matches(name, policy.get("safety_paths", [])) and self.differs(name, self.base_version(name, base)):
                self.put_version(name, self.base_version(name, base), self.base_mode(name))
                reverted.append(name)
        files, modes = self.snapshot()
        record = {"round": number, "reverted": reverted, "files": files, "modes": modes}
        # The record names every changed file; in a large order it exceeds the state document limit. The artifact
        # holds it, and the state keeps its digest, so a changed or missing artifact fails the gates that read it.
        name = "rounds/" + str(number) + "/handoff.json"
        self.save(name, record)
        self.update(handoff={"round": number, "reverted": reverted, "record": name, "digest": sha(record)})
        return {"round": number, "reverted": reverted, "files": sorted(files)}

    def handoff_record(self, state: dict[str, Any]) -> dict[str, Any]:
        """The handoff of the state's current round with its files and modes, or {} when the round has none."""
        handoff = state.get("handoff") or {}
        if handoff.get("round") != state.get("round"):
            return {}
        try:
            record = self.read(str(handoff["record"]))
        except (KeyError, OSError, ValueError) as exc:
            raise ValueError("The handoff record of round " + str(handoff.get("round")) + " cannot be read") from exc
        if sha(record) != handoff.get("digest") or record.get("round") != handoff.get("round"):
            raise ValueError("The handoff record of round " + str(handoff.get("round")) + " does not match the run state")
        return record

    def back_to_handoff(self, handoff: dict[str, Any], safety: list[str], skip: list[str]) -> list[str]:
        """Restore every file outside safety paths that opus changed after the handoff. Returns those paths."""
        restored, base = [], self.base_files()
        files, modes = handoff["files"], handoff.get("modes") or {}
        for name in sorted(set(changed(self.cwd)) | set(files)):
            if matches(name, safety) or name in skip:
                continue
            want = files[name] if name in files else self.base_version(name, base)
            mode = self.base_mode(name, modes if name in files else None)
            if not self.differs(name, want, mode):
                continue
            self.put_version(name, want, mode)
            restored.append(name)
        return restored

    def run_oracle_check(self, check: dict[str, Any]) -> dict[str, Any]:
        """An oracle check. {oracle_runner} becomes the command in the oracle's runner_env variable, and {oracle} the
        path of a temporary copy of the oracle's pinned checkout, removed after the check. The record keeps the
        placeholders, and the output masks the command and the paths, so logs and briefs never show what or where
        the oracle is."""
        template = check["argv"]
        entry = next(e for e in oracles(self.policy()) if e["id"] == check["oracle"])
        runner: list[str] = []
        if ORACLE_RUNNER in template:
            try:
                runner = oracle_runner(entry)
            except ValueError as exc:
                return oracle_refusal(check, "The oracle " + check["oracle"] + " " + str(exc))
        argv = [part for a in template for part in (runner if a == ORACLE_RUNNER else [a])]
        copy, source = None, None
        if any("{oracle}" in a for a in argv):
            try:
                source, commit = oracle_checkout(parse_oracle_source(os.environ.get(str(entry["source_env"]), "")),
                                                 allowed=oracle_repos(self.policy()))
            except OracleRefused as exc:
                return oracle_refusal(check, "The oracle " + check["oracle"] + ": " + str(exc))
            except ValueError:
                return oracle_refusal(check, "The oracle " + check["oracle"] + " is not available on this machine")
            result, copy = self.run_in_oracle_copy({**check, "argv": argv}, source, commit)
        else:
            result = self.run({**check, "argv": argv})
        # The command as it ran, then the paths; last, the command's own parts that hold {oracle}, which the second
        # pass sees again once the paths are masked. A part shorter than 3 characters (an option such as -m) names
        # nothing and stays, so the output stays readable.
        hidden = [r for r in [*runner, " ".join(runner)] if len(r) >= 3]
        paths = {name for p in (copy, source) if p for name in (str(p), os.path.realpath(p))}
        ran = {(r.replace("{oracle}", str(copy)) if copy else r): ORACLE_RUNNER for r in hidden}
        for key in ("stdout", "stderr"):
            result[key] = mask_all(mask_all(result[key], {**ran, **dict.fromkeys(paths, "{oracle}")}),
                                   dict.fromkeys(hidden, ORACLE_RUNNER))
        return {**result, "argv": template, "oracle": check["oracle"]}

    def run_in_oracle_copy(self, check: dict[str, Any], source: Path, commit: str) -> tuple[dict[str, Any], Path | None]:
        """Run the check with {oracle} as a temporary copy of the oracle, removed afterwards, also when the check
        fails or times out, or Archon signals the gate. A copy that stays fails the check, without naming its path."""
        holder: list[Path] = []  # the copy's folder, once made
        copies = oracles_root() / "copies"

        left = "The temporary copy of the oracle " + check["oracle"] + " could not be removed"

        def removed() -> bool:
            gone = all(remove_tree(h) for h in holder)
            if not gone:  # also when the check does not return: a signal, or an error in run()
                print(left, file=sys.stderr)
            return gone
        with cleanup_on_signal(removed):
            try:
                copies.mkdir(parents=True, exist_ok=True)
                holder.append(Path(tempfile.mkdtemp(dir=copies)))
                copy = holder[0] / "oracle"
                oracle_copy(source, commit, copy)
            except (OSError, ValueError):
                failed = "Copying the oracle " + check["oracle"] + " for the check failed"
                return oracle_refusal(check, failed if removed() else failed + ". " + left), None
            try:
                result = self.run({**check, "argv": [a.replace("{oracle}", str(copy)) for a in check["argv"]]})
            finally:
                gone = removed()
        return (result if gone else {**result, "exit_code": None, "stderr": result["stderr"] + "\n" + left}), copy

    def restore(self, name: str) -> None:
        """Put a withheld file back to HEAD, or remove it when HEAD does not have it. The name is literal: a name
        with glob characters restores only itself."""
        if execute(["git", "cat-file", "-e", "HEAD:" + name], self.cwd)["exit_code"] == 0:
            git(self.cwd, "--literal-pathspecs", "checkout", "HEAD", "--", name)
        else:
            path = self.cwd / name
            if path.is_file() or path.is_symlink():
                path.unlink()
            elif path.is_dir():
                shutil.rmtree(path)
            execute(["git", "--literal-pathspecs", "rm", "-q", "--cached", "--ignore-unmatch", "--", name], self.cwd)

    def earlier_content(self, name: str, base: dict[str, Any] | None) -> tuple[bytes, bool]:
        """What the leak filter compares a changed file with: its round base version when the round recorded one,
        else HEAD's. Also whether the name is new."""
        if base and name in base:
            earlier = base[name]
            old = (subprocess.run(["git", "cat-file", "blob", earlier], cwd=self.cwd, capture_output=True,
                                  check=True).stdout if earlier else b"")
            return old, earlier is None
        head = subprocess.run(["git", "cat-file", "blob", "HEAD:" + name], cwd=self.cwd, capture_output=True)
        return (head.stdout if head.returncode == 0 else b""), head.returncode != 0

    def keep_withheld(self, leaks: list[dict[str, Any]], base: dict[str, Any], number: int) -> None:
        """Before the gate removes a withheld file: a copy in the round's artifacts, which stay on this machine and
        are never committed, and the numbers of the lines with findings. The implementer edits those lines in the
        copy instead of writing the file again blind. The finding still holds no text."""
        for leak in leaks:
            path = self.cwd / leak["file"]
            if path.is_symlink() or not path.is_file():
                continue
            content = path.read_bytes()
            copy = self.artifacts / "rounds" / str(number) / "withheld" / leak["file"]
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(content)
            leak["copy"] = str(copy)
            leak["lines"] = leakguard.finding_lines(self.earlier_content(leak["file"], base)[0], content, self.terms(),
                                                   literals=self.literals())

    def round_changes(self, base: dict[str, Any] | None = None) -> list[tuple[str, str | bytes | None, bool]]:
        """What the leak filter scans: (real name, added content, name is new) for every file that differs from HEAD,
        each compared with its round base version when the round recorded one (the merge result of an open merge),
        else with HEAD.
        The names come from git in machine form (status -z), never from diff text, so a name with a space, a quote
        or a non-ASCII character stays whole. The added content comes from the file itself, so no diff attribute
        and no line content can hide it: added lines for text, the whole content for a file with a NUL byte. It is
        None for an entry that cannot be read. A deleted file adds nothing."""
        execute(["git", "add", "-A", "--intent-to-add"], self.cwd)
        changes: list[tuple[str, str | bytes | None, bool]] = []
        for name in changed(self.cwd):
            path = self.cwd / name
            if path.is_symlink():
                content: bytes | None = os.fsencode(os.readlink(path))
            elif path.is_file():
                content = path.read_bytes()
            elif path.exists():
                content = None  # a directory that git lists as one entry: a nested repository
            elif "\ufffd" in name:
                raise ValueError("A changed file has a name that is not UTF-8; the leak filter cannot scan it")
            else:
                continue
            old, is_new = self.earlier_content(name, base)
            added = None if content is None else leakguard.added_text(old, content)
            changes.append((name, added, is_new))
        return changes

    def has_markers(self, name: str) -> bool:
        try:
            text = (self.cwd / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        return bool(re.search(r"^(<{7}|={7}|>{7})( |$)", text, re.M))

    # -- independent QA
    def qa_prepare(self, data: dict[str, Any]) -> dict[str, Any]:
        self.approved()
        _, state = self.state.get()
        qa = self.cwd / QA_DIR
        if qa.exists():
            shutil.rmtree(qa)
        if changed(self.cwd):
            raise ValueError("The candidate checkout is not clean before QA")
        setup = [self.run(c) for c in self.policy().get("qa_setup", [])]
        if changed(self.cwd):
            raise ValueError("qa_setup changed tracked files; it may only build and install")
        failed = [s["id"] for s in setup if s["exit_code"] != 0]
        # The record binds the setup result to the commit. The QA gate reads it: a failed setup command fails QA.
        logs = {}
        for s in setup:
            path = self.artifacts / "rounds" / str(state["round"]) / "qa-setup" / (s["id"] + ".log")
            path.parent.mkdir(parents=True, exist_ok=True)
            write_command_log(path, s["argv"], s["stdout"], s["stderr"])
            logs[s["id"]] = str(path)
        self.save("rounds/" + str(state["round"]) + "/qa-setup.json", {
            "round": state["round"], "commit": self.head(), "failed": failed, "logs": logs,
            "passed": [s["id"] for s in setup if s["exit_code"] == 0]})
        return {"round": state["round"], "commit": self.head(), "setup_failed": failed,
                "executables": self.policy()["qa_allowed_executables"]}

    def setup_failures(self, number: int, commit: str | None) -> dict[str, str]:
        """The qa_setup commands that keep QA from passing, each with one line that says why: the command failed at
        this commit, or it has no record of a pass at this commit. qa_setup is binding, not best effort."""
        commands = [str(c["id"]) for c in self.policy().get("qa_setup", [])]
        try:
            record = self.read("rounds/" + str(number) + "/qa-setup.json") if commands else {}
        except (OSError, ValueError):
            record = {}
        if not isinstance(record, dict) or record.get("commit") != commit:
            return {c: "qa_setup command " + c + " did not run at this commit" for c in commands}
        return {c: "qa_setup command " + c + " failed at this commit; log: " + str((record.get("logs") or {}).get(c))
                for c in commands if c not in (record.get("passed") or [])}

    def qa(self, data: dict[str, Any]) -> dict[str, Any]:
        """Run QA's own tests at the exact commit, then remove them. Requirement coverage is computed here."""
        report = data.get("report") or {}
        spec, policy = self.approved(), self.policy()
        revision, state = self.state.get()
        number, commit = state["round"], state.get("checkpoint", {}).get("commit")
        try:
            if self.head() != commit:
                raise ValueError("QA must test the checkpoint commit")
            self.clear_sandbox_leftovers()
            requirements = {r["id"]: r for r in spec["requirements"]}
            stray = [n for n in changed(self.cwd) if not n.startswith(QA_DIR + "/")]
            tests, results, defects = report.get("tests", []), [], report.get("defects", [])
            problems, stale = [], []
            # An earlier passing test that QA lists again unchanged, without writing its files again, still counts:
            # it is carried or run again from its saved files, not refused (issue #114).
            passed_before = {str(t.get("id")): t for t in (state.get("qa_passed") or {}).get("tests", [])
                             if isinstance(t, dict)}
            restated = set()
            # QA tests run one after another in one node. A list that cannot end before the node ends is refused
            # before any test runs, so a hang cannot cost the whole node.
            budget = self.qa_budget(tests, state, commit)
            refused = budget is not None
            if refused:
                problems.append(budget)
            for test in (tests if isinstance(tests, list) and not refused else []):
                verdict, value = self.qa_test_rules(test, policy, requirements, passed_before)
                if verdict == "problem":
                    problems.append(value)
                    continue
                if verdict == "restated":
                    restated.add(str(test.get("id")))
                    continue
                argv, folder, refs = value
                result = self.run({"id": str(test.get("id")), "argv": argv,
                                   "timeout_seconds": self.qa_timeout(test)},
                                  self.cwd / folder)
                results.append({"id": result["id"], "requirement_ids": refs, "exit_code": result["exit_code"],
                                "timed_out": result["timed_out"], "output": tail(result["stdout"] + result["stderr"], 3000),
                                "argv": argv, "cwd": folder, "timeout_seconds": self.qa_timeout(test)})
            if not refused:
                results += self.rerun_qa(state, commit, {str(t.get("id")) for t in tests if isinstance(t, dict)}
                                         - restated, requirements)
                stale = self.stale_after_sync(state, commit, results)
                gone = {t["id"] for t in stale}
                results = [t for t in results if t["id"] not in gone]
                problems += [t["id"] + ": stale_after_sync: it passed at " + str(state["qa_passed"]["commit"])[:12]
                             + " and fails now only because the target merge changed " + ", ".join(t["files"][:10])
                             + ". Compare with reference_commit " + str(state["reference_commit"])[:12]
                             + " and write it again" for t in stale]
            stray += [n for n in changed(self.cwd) if not n.startswith(QA_DIR + "/") and n not in stray]
            saved = self.artifacts / "rounds" / str(number) / "qa-tests"
            if (self.cwd / QA_DIR).is_dir():
                shutil.copytree(self.cwd / QA_DIR, saved, dirs_exist_ok=True, ignore=qa_archive_skip)
        finally:
            self.clean_qa()
        # A failed qa_setup command is a defect of the candidate at this commit: QA's tests ran without what the
        # command was to build, so their result proves nothing. The round is not ready and the implementer repairs.
        setup_lines = self.setup_failures(number, commit)
        setup_failed = sorted(setup_lines)
        if setup_failed:
            defects = [setup_lines[c] for c in setup_failed] + (defects if isinstance(defects, list) else [str(defects)])
        checks = {c["id"]: c for c in self.read("rounds/" + str(number) + "/checkpoint.json")["checks"]}
        # A QA retry tests the same commit again. Tests that passed there in an earlier round still count, so a
        # retry adds the missing tests instead of starting over. A new commit starts coverage from zero.
        earlier = state.get("qa_passed") or {}
        carried = [t for t in earlier.get("tests", []) if earlier.get("commit") == commit]
        evidence = results + carried
        coverage = {}
        for rid, req in requirements.items():
            method = req["verification"]
            if method == "test":
                ran = [t for t in evidence if rid in t["requirement_ids"]]
                ok = bool(ran) and all(t["exit_code"] == 0 for t in ran)
            elif method == "oracle" or method.startswith("oracle:"):
                oracle = [c for c in checks.values() if c["oracle"] and method in ("oracle", "oracle:" + str(c["oracle"]))]
                ok = bool(oracle) and all(c["exit_code"] == 0 for c in oracle)
            elif method.startswith("radio:"):
                coverage[rid] = "PENDING"
                continue
            else:
                ok = checks.get(method[6:], {}).get("exit_code") == 0
            coverage[rid] = "PASS" if ok else "FAIL"
        # A requirement QA was to test but wrote no test for is QA's gap, not a product defect: QA runs again.
        untested = sorted(rid for rid, req in requirements.items()
                          if req["verification"] == "test" and not any(rid in t["requirement_ids"] for t in evidence))
        problems += ["no test for " + rid + "; write one from its acceptance criteria" for rid in untested
                     if not refused and not any(rid in str(d) for d in defects)]
        if setup_failed:
            status = "FAIL"
        elif report.get("status") == "BLOCKED":
            status = "BLOCKED"
        elif stray or problems and not defects and all(t["exit_code"] == 0 for t in results):
            # A product failure comes first (issue #122): the implementer repairs, and QA's problems reach QA in the
            # next round's brief. A stray change stays QA's defect: its tests ran on a changed tree.
            status = "QA_DEFECT"
        else:
            status = "PASS" if all(v in ("PASS", "PENDING") for v in coverage.values()) and not defects else "FAIL"
        result = {"round": number, "commit": commit, "status": status, "coverage": coverage, "tests": results,
                  "carried_tests": [{"id": t["id"], "round": t["round"], "requirement_ids": t["requirement_ids"]} for t in carried],
                  "defects": defects, "problems": problems, "stray": stray, "observations": report.get("observations", []),
                  "blocked_reason": report.get("blocked_reason"), "setup_failed": setup_failed,
                  "stale_after_sync": [{k: t[k] for k in ("id", "requirement_ids", "files", "output")} for t in stale]}
        self.save("rounds/" + str(number) + "/qa.json", result)
        state.update(qa={"round": number, "status": status, "uncovered": sorted(k for k, v in coverage.items() if v != "PASS")},
                     qa_passed={"commit": commit, "tests": carried + [
                         {"id": t["id"], "round": number, "requirement_ids": t["requirement_ids"], "exit_code": 0,
                          "argv": t.get("argv"), "cwd": t.get("cwd") or "", "timeout_seconds": t.get("timeout_seconds", 300)}
                         for t in results if t["exit_code"] == 0]})
        self.put_state(revision, state)
        return {k: result[k] for k in ("round", "status", "coverage", "problems", "stray")}

    def qa_test_rules(self, test: dict[str, Any], policy: dict[str, Any], requirements: dict[str, Any],
                      passed_before: dict[str, Any]) -> tuple[str, Any]:
        """The QA gate's rules for one listed test, without running it. ("problem", text) for a refused test,
        ("restated", None) for an earlier passing test listed again unchanged, ("run", (argv, folder, refs)) for a
        test the gate runs. The QA gate and QA's qa_check tool use the same rules (issue #185)."""
        argv = test.get("argv")
        name = str(test.get("id"))
        try:
            safe_argv(argv)
        except ValueError as exc:
            return "problem", name + ": " + str(exc)
        if argv[0] not in policy["qa_allowed_executables"]:
            return "problem", (name + ": executable " + argv[0][:100] + " is not allowed; use one of "
                               + ", ".join(policy["qa_allowed_executables"]))
        if "-c" in argv or "-e" in argv:
            return "problem", name + ": inline code (-c, -e) is not allowed; run a file QA wrote"
        try:
            folder = self.qa_cwd(test)
        except ValueError as exc:
            return "problem", name + ": " + str(exc)
        # A QA test runs at least one regular file QA wrote. Other QA paths (a build or target directory, an output
        # file that does not exist yet) may appear, but none may lead out of QA_DIR. Paths are read from the test's
        # folder (cwd), as the command reads them.
        paths = self.qa_paths(argv, folder)
        # A QA file, or a QA folder that holds one (pytest .factory-qa/py, cargo test in QA's crate): the tool finds
        # only QA's files there (issue #137).
        files = [a for a in paths if (self.cwd / a).is_file() and not (self.cwd / a).is_symlink() or self.qa_home(a)]
        if not files and self.qa_home(folder):
            files = [folder]
        same = passed_before.get(name) or {}
        if (not files and same.get("argv") == argv and (same.get("cwd") or "") == folder
                and all(self.inside_qa(a) for a in paths)):
            return "restated", None
        if not files or any(not self.inside_qa(a) for a in paths):
            return "problem", name + ": must run a file QA wrote under " + QA_DIR + "/"
        refs = [r for r in test.get("requirement_ids", []) if r in requirements]
        if not refs:
            return "problem", name + ": names no approved requirement"
        return "run", (argv, folder, refs)

    def qa_check(self, data: dict[str, Any]) -> dict[str, Any]:
        """QA's tool (issue #185): what the QA gate would say about this test list, before QA returns it. The problems
        it would report for each test, and the requirements with `verification: test` that no valid test covers.
        Earlier passing tests count: the gate carries them at the same commit and runs them again at a new one. Runs
        no test; the QA gate still decides."""
        spec, policy = self.approved(), self.policy()
        _, state = self.state.get()
        commit = state.get("checkpoint", {}).get("commit")
        tests = data.get("tests")
        if not isinstance(tests, list):
            raise ValueError("tests must be the list of tests QA intends to return")
        requirements = {r["id"]: r for r in spec["requirements"]}
        earlier = [t for t in (state.get("qa_passed") or {}).get("tests", []) if isinstance(t, dict)]
        passed_before = {str(t.get("id")): t for t in earlier}
        problems, covered = [], set()
        budget = self.qa_budget(tests, state, commit)
        if budget:
            problems.append(budget)
        listed = set()
        for test in tests:
            if not isinstance(test, dict):
                problems.append("each test is an object with id, argv and requirement_ids")
                continue
            listed.add(str(test.get("id")))
            verdict, value = self.qa_test_rules(test, policy, requirements, passed_before)
            if verdict == "problem":
                problems.append(value)
            elif verdict == "restated":
                covered |= set(passed_before[str(test.get("id"))].get("requirement_ids") or [])
            else:
                covered |= set(value[2])
        # An earlier test that QA does not list again still counts; one whose id QA used again is replaced.
        covered |= {r for t in earlier if str(t.get("id")) not in listed for r in t.get("requirement_ids") or []}
        untested = sorted(rid for rid, req in requirements.items() if req["verification"] == "test" and rid not in covered)
        return {"problems": problems[:50], "untested": untested,
                "ok": not problems and not untested}

    @staticmethod
    def qa_timeout(test: dict[str, Any]) -> int:
        """The seconds a QA test may run: its timeout_seconds, or the default, at least 1 and never more than the cap. A
        negative value would otherwise lower the sum that qa_budget checks."""
        return max(1, min(QA_TEST_TIMEOUT_MAX, int(test.get("timeout_seconds", QA_TEST_TIMEOUT_DEFAULT))))

    def qa_budget(self, tests: Any, state: dict[str, Any], commit: str | None) -> str | None:
        """None when the tests QA lists, plus the earlier tests that run again at a new commit, can end within the
        qa-run node. Otherwise the problem that tells QA what to cut. Each test counts with its timeout_seconds, the
        default when it has none, and never more than the cap, as it runs."""
        listed = [t for t in tests if isinstance(t, dict)] if isinstance(tests, list) else []
        ids = {str(t.get("id")) for t in listed}
        earlier = state.get("qa_passed") or {}
        again = [t for t in earlier.get("tests", []) if isinstance(t, dict) and str(t.get("id")) not in ids] \
            if earlier.get("commit") != commit else []
        try:
            items = [(str(t.get("id")), self.qa_timeout(t)) for t in listed + again]
        except (TypeError, ValueError):
            return None  # a malformed timeout_seconds is refused with its test, as before
        limit = NODE_TIMEOUT_SECONDS["qa-run"] - GATE_MARGIN_SECONDS
        seconds = sum(s for _, s in items)
        if seconds <= limit:
            return None
        return ("QA_DEFECT: the tests can take " + str(seconds) + " s together (" + ", ".join(n + " " + str(s) for n, s in items)
                + "); the QA run allows " + str(limit) + " s. No test ran. Lower timeout_seconds by " + str(seconds - limit)
                + " s in total, or write fewer tests; a test without timeout_seconds counts "
                + str(QA_TEST_TIMEOUT_DEFAULT) + " s")

    def rerun_qa(self, state: dict[str, Any], commit: str, new_ids: set[str],
                 requirements: dict[str, Any]) -> list[dict[str, Any]]:
        """QA tests that passed at an earlier commit run again at this one, from the round's archive, so a repair
        round does not cost QA its earlier tests. QA's own files win: a test whose file QA wrote again, or whose id QA
        used again, is replaced, not run. A re-run counts like a new test; a failing one fails its requirement."""
        earlier = state.get("qa_passed") or {}
        if not earlier.get("tests") or earlier.get("commit") == commit:
            return []  # nothing earlier, or the same commit: those results still count (carried)
        root, results = self.cwd / QA_DIR, []
        for test in earlier["tests"]:
            argv, refs = test.get("argv"), [r for r in test.get("requirement_ids", []) if r in requirements]
            if not argv or not refs or str(test["id"]) in new_ids:
                continue
            saved = self.artifacts / "rounds" / str(test["round"]) / "qa-tests"
            folder = test.get("cwd") or ""
            # QA paths in argv may also name a folder or a test name filter; one saved file is enough, as in qa().
            needed = self.qa_paths(argv, folder)
            sources = [saved / Path(n).relative_to(QA_DIR) for n in needed]
            # A test in QA's own project folder may name no file; its saved folder is enough (issue #137).
            home = folder == QA_DIR or folder.startswith(QA_DIR + "/")
            homes = sources + ([saved / Path(folder).relative_to(QA_DIR)] if home else [])
            if not saved.is_dir() or not (any(s.is_file() for s in sources) or any(
                    s.is_dir() and any(f.is_file() for f in s.rglob("*")) for s in homes)):
                continue
            if any(s.is_file() and (self.cwd / n).is_file() and (self.cwd / n).read_bytes() != s.read_bytes()
                   for n, s in zip(needed, sources)):
                continue  # QA wrote this file again: its new test replaces the earlier one
            for source in saved.rglob("*"):
                target = root / source.relative_to(saved)
                if source.is_file() and not source.is_symlink() and not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
            # Checked after the restore: a cwd inside QA_DIR exists only once the saved files are back (issue #116).
            if (not all(self.inside_qa(n) for n in needed) or (folder and not (self.cwd / folder).is_dir())
                    or home and not self.qa_home(folder)):
                continue
            result = self.run({"id": str(test["id"]), "argv": argv, "timeout_seconds": test.get("timeout_seconds", 300)},
                              self.cwd / folder)
            results.append({"id": result["id"], "requirement_ids": refs, "exit_code": result["exit_code"],
                            "timed_out": result["timed_out"], "output": tail(result["stdout"] + result["stderr"], 3000),
                            "argv": argv, "cwd": folder, "timeout_seconds": test.get("timeout_seconds", 300),
                            "rerun": True})
        return results

    def names_between(self, old: str, new: str) -> set[str]:
        """The files that differ between two commits."""
        out = git(self.cwd, "diff", "--name-only", "--no-renames", "-z", old, new)
        return {n for n in out.split("\0") if n}

    def stale_after_sync(self, state: dict[str, Any], commit: str, results: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The earlier QA tests that fail at this commit only because of files the target merge changed since they
        passed. A test that pins content of the run's base ("file X is unchanged") fails after a merge of a target that
        changed X, though the run changed nothing there, and the implementer cannot fix a QA test. Each failing re-run
        runs once more with those files put back to the version where the test passed; it is stale when it passes
        there, passes there too with the run's own files at the target's version (it does not need the run's
        change), and fails with only the target's merge (the merge alone breaks it). A test of the run's feature, or
        a run file that depends on a target file, fails one of these and stays a product failure. The files go back
        to the committed version in every case, or the gate raises: it never leaves them reverted. A test
        without time left in the qa-run node keeps its failure."""
        earlier = (state.get("qa_passed") or {}).get("commit")
        reference = state.get("reference_commit")
        failing = [t for t in results if t.get("rerun") and t["exit_code"] != 0]
        if not earlier or not reference or earlier == commit or not failing:
            return []
        found = execute(["git", "merge-base", earlier, reference], self.cwd)
        if found["exit_code"] != 0:
            return []
        upstream = self.names_between(found["stdout"].strip(), reference)
        # The run's own change at this commit; the merge of the target is not part of it.
        own = self.names_between(reference, commit)
        files = sorted(n for n in upstream - own if not n.startswith(QA_DIR + "/"))
        if not files:
            return []
        own_files = sorted(n for n in own if not n.startswith(QA_DIR + "/"))

        def versions_at(commit_id: str, names: list[str]) -> dict[str, tuple[str | None, str]] | None:
            found_versions = {}
            for name in names:
                entry = execute(["git", "--literal-pathspecs", "ls-tree", commit_id, "--", name],
                                self.cwd)["stdout"].split()
                if entry and entry[1] != "blob":
                    return None  # a submodule: nothing to put back
                found_versions[name] = (entry[2], entry[0]) if entry else (None, "100644")
            return found_versions

        versions, own_versions = versions_at(earlier, files), versions_at(reference, own_files)
        if versions is None or own_versions is None:
            return []
        left = NODE_TIMEOUT_SECONDS["qa-run"] - GATE_MARGIN_SECONDS - sum(t.get("timeout_seconds", 300) for t in results)
        probes = []
        for test in failing:
            if 3 * test.get("timeout_seconds", 300) > left:
                break
            left -= 3 * test.get("timeout_seconds", 300)
            probes.append(test)

        def passes(test: dict[str, Any]) -> bool:
            again = self.run({"id": test["id"], "argv": test["argv"], "timeout_seconds": test["timeout_seconds"]},
                             self.cwd / test["cwd"])
            return again["exit_code"] == 0

        stale = []
        try:
            for name, (blob, mode) in versions.items():
                self.put_version(name, blob, mode)
            passing = [t for t in probes if passes(t)]
            for name, (blob, mode) in own_versions.items():
                self.put_version(name, blob, mode)
            passing = [t for t in passing if passes(t)]
            for name in files:
                self.restore(name)
            for test in passing:
                if not passes(test):
                    stale.append({"id": test["id"], "requirement_ids": test["requirement_ids"], "files": files,
                                  "output": test["output"]})
        finally:
            for name in files + own_files:
                self.restore(name)
        dirty = sorted(set(files + own_files) & set(changed(self.cwd)))
        if dirty:
            raise ValueError("The target's files are not back at their committed version: " + ", ".join(dirty[:10]))
        return stale

    def qa_cwd(self, test: dict[str, Any]) -> str:
        """The folder a QA test runs in, relative to the checkout: "" for the checkout itself. A test that names
        `cwd` runs in that folder, which must be a real folder inside the checkout and not inside .git."""
        cwd = test.get("cwd")
        if cwd in (None, "", "."):
            return ""
        if not isinstance(cwd, str) or os.path.isabs(cwd) or "\\" in cwd:
            raise ValueError("cwd must be a folder relative to the checkout")
        relative = os.path.normpath(cwd)
        folder = self.cwd / relative
        root = self.cwd.resolve()
        if relative.startswith("..") or ".git" in Path(relative).parts or folder.is_symlink() or not folder.is_dir() \
                or root not in folder.resolve().parents:
            raise ValueError("cwd must be a folder inside the checkout")
        return relative

    def qa_paths(self, argv: list[str], cwd: str) -> list[str]:
        """The arguments of a QA test that name something in QA_DIR, as paths relative to the checkout. Each one is
        read from the test's folder, so `../../.factory-qa/x` from a package folder counts. A `--name=value` option
        counts by its value; a test selector after the file (file::name) by its file part. An argument that names
        QA_DIR but leads out of it (`.factory-qa/../src`) is returned as written, so the caller refuses it."""
        found = []
        for arg in argv[1:]:
            value = arg.split("=", 1)[1] if arg.startswith("--") and "=" in arg else arg
            value = value.split("::", 1)[0]
            if not value or os.path.isabs(value):
                continue
            joined = os.path.join(cwd, value)
            relative = os.path.normpath(joined)
            if relative.startswith(QA_DIR + "/"):
                found.append(relative)
            elif QA_DIR in Path(joined).parts:
                found.append(joined)  # names QA_DIR but leads out of it: inside_qa refuses it
        return found

    def qa_home(self, folder: str) -> bool:
        """The test's folder is QA's own project inside QA_DIR (a test crate, a package) and holds a regular file QA
        wrote. A tool run there without a file argument (cargo test, go test, unittest discover) finds QA's files."""
        if not folder or not (folder == QA_DIR or folder.startswith(QA_DIR + "/")) or not self.inside_qa(folder):
            return False
        return any(f.is_file() and not f.is_symlink() for f in (self.cwd / folder).rglob("*"))

    def inside_qa(self, path: str) -> bool:
        """The path, with every symlink resolved, stays in QA_DIR."""
        root = (self.cwd / QA_DIR).resolve()
        target = (self.cwd / path).resolve()
        return target == root or root in target.parents

    def clean_qa(self) -> None:
        qa = self.cwd / QA_DIR
        if qa.exists():
            shutil.rmtree(qa)
        for name in changed(self.cwd):
            if not self.merging():
                self.restore(name)

    # -- physical radio
    def radio_preconditions(self) -> tuple[str, dict[str, Any]]:
        """Why the candidate may not go to the radio yet ("" when it may), and the round's checkpoint."""
        revision, state = self.state.get()
        number = state.get("round", 0)
        verdict = state.get("verdict") or {}
        if not (verdict.get("ready") and verdict.get("radio_pending")):
            return "the rounds did not validate the candidate", {}
        point = self.read("rounds/" + str(number) + "/checkpoint.json")
        qa_path = self.artifacts / "rounds" / str(number) / "qa.json"
        qa = json.loads(qa_path.read_text(encoding="utf-8")) if qa_path.exists() else {}
        oracle = [c for c in point["checks"] if c["oracle"]]
        return ("not every project check passed" if any(c["exit_code"] != 0 for c in point["checks"]) else
                "no oracle check ran" if not oracle else
                "the oracle fixtures changed" if not point["fixtures_unchanged"] else
                "the round had leaks or conflict markers" if point["leaks"] or point["markers"] else
                "independent QA did not pass" if qa.get("status") != "PASS" else
                "the candidate is not the tested commit" if qa.get("commit") != self.head() or point["commit"] != self.head() else
                "the checkout is not clean" if changed(self.cwd) else ""), point

    def ahead_of_target(self) -> bool:
        """The candidate contains the current target, as publish requires."""
        _, target = self.target()
        return execute(["git", "merge-base", "--is-ancestor", target, "HEAD"], self.cwd)["exit_code"] == 0

    def radio_plan(self, data: dict[str, Any]) -> dict[str, Any]:
        """The radio session the operator is asked for: only for a candidate already validated against the oracle."""
        spec, policy = self.approved(), self.policy()
        _, state = self.state.get()
        used = radio_checks_for(spec["requirements"], policy)
        refused, _ = self.radio_preconditions() if used else ("", {})
        if used and not refused:
            # The radio session can wait for hours. When the target already moved, publish would refuse afterwards,
            # and the operator's session would be lost; a continuation run from this branch syncs and validates first.
            refused = (("the target advanced since the last round; continue with a new run from this run's branch"
                        if not self.ahead_of_target() else "")
                       or "; ".join(radio_port_problems(policy, {c["radio"] for c in used})))
        ready = bool(used) and not refused
        # Without this record, result would still say "the radio session comes next".
        self.update(radio_refused={"commit": self.head(), "reason": refused} if used and refused else None)
        return {"ready": ready, "reason": refused or ("" if used else "The specification uses no radio check"),
                "session": self.radio_ask(state.get("round"), policy, used) if ready else ""}

    def radio_ask(self, number: Any, policy: dict[str, Any], used: list[dict[str, Any]]) -> str:
        """The operator's ask for the radio session. Its full text, with the setup and the steps of every check, is
        the artifact radio-session.md, published once per text (publish_ask_detail)."""
        head = ("Round " + str(number) + ": candidate " + self.head()[:12] + " passed every project check, every oracle "
                "check and independent QA and is ready for the physical radio.")
        answer = ("Approve when the radio is connected and you are at it; the checks start at once. Reject to end the "
                  "radio stage without touching the radio.")
        (self.artifacts / RADIO_SESSION).write_text(head + "\n\n" + radio_session_text(policy, used) + "\n\n" + answer
                                                   + "\n", encoding="utf-8")
        published = self.publish_ask_detail(RADIO_SESSION, "rcf-deliver run " + self.order_id + ": the radio session for "
                                            + self.head()[:12] + " waits for the operator. Approve or reject in the "
                                            "run, not here.")
        return ask.ask_for(published, head + " " + answer, [], [], what="radio session",
                           counted=("radio checks", [c["id"] + (" (writes to the radio)" if c.get("writes") else
                                                                " (read only)") for c in used]))

    def radio(self, data: dict[str, Any]) -> dict[str, Any]:
        """Run the specification's radio checks on the physical radio. Only a candidate that already passed every
        project check, every oracle check and independent QA at this exact commit gets here. Each command opens
        exactly the configured port; one run at a time per radio."""
        spec, policy = self.approved(), self.policy()
        revision, state = self.state.get()
        number = state.get("round", 0)
        if not spec.get("radio_checks"):
            result = {"round": number, "commit": self.head(), "checks": [], "status": "SKIPPED",
                      "reason": "The specification uses no radio check"}
            self.save("rounds/" + str(number) + "/radio.json", result)
            return {k: result[k] for k in ("round", "status", "reason")}
        refused, point = self.radio_preconditions()
        decision = data.get("decision")
        used = radio_checks_for(spec["requirements"], policy)
        result: dict[str, Any] = {"round": number, "commit": self.head(), "checks": []}
        if not used:
            result.update(status="SKIPPED", reason="The specification uses no radio check")
        elif not isinstance(decision, dict) or decision.get("decision") != "approve":
            result.update(status="DECLINED", reason="The operator did not start the radio session")
        elif refused:
            result.update(status="REFUSED", reason="Not validated against the oracle yet: " + refused)
        elif state.get("radio_session"):
            result.update(status="BLOCKED", reason="This run already had its radio session; start a new run from its branch")
        else:
            ports, problem = {}, "; ".join(radio_port_problems(policy, {c["radio"] for c in used}))
            places: dict[str, BenchRadio] = {}  # the radios on the bench host (docs/bench.md)
            for radio in radios(policy):
                if problem or not any(c["radio"] == radio["id"] for c in used):
                    continue
                port = os.environ[radio["port_env"]]
                if radio.get("host_env"):
                    places[radio["id"]] = bench_radio(policy, radio)  # its variables passed radio_port_problems
                elif not Path(port).exists():
                    problem = "The radio " + ("`" + radio["id"] + "` " if radio["id"] != "default" else "") + "is not attached (" + port + " is missing)"
                    break
                ports[radio["id"]] = (port, radio.get("lock_wait_seconds", 1800))
            keys = [(places[i].alias, p) if i in places else port_key(p) for i, (p, _) in ports.items()]
            if not problem and len(set(keys)) != len(keys):
                problem = "Two radios share one port"
            if problem:
                result.update(status="BLOCKED", reason=problem)
            else:
                with contextlib.ExitStack() as stack:
                    # Every lock first; only then is the session recorded, so a resume after a failed lock may retry.
                    locks, benches = {}, set()
                    for radio_id, (port, wait) in ports.items():
                        if radio_id in places:
                            place = places[radio_id]
                            if (place.alias, place.jobs) not in benches:
                                why = stack.enter_context(bench_lock(
                                    place, self.order_id, bench.setting(policy["bench"], "lock_wait_seconds"), result))
                                if why:
                                    result.update(status="BLOCKED", reason="The bench lock was not taken: " + why)
                                    break
                                benches.add((place.alias, place.jobs))
                            continue
                        lock = radio_lock(port, wait)
                        if not stack.enter_context(lock):
                            result.update(status="BLOCKED", reason="Another run holds the radio" + ("" if radio_id == "default" else " `" + radio_id + "`"))
                            break
                        locks[radio_id] = lock
                    name = bench_checkout_name(self.cwd, policy) if places else ""
                    if result.get("status") != "BLOCKED":
                        # The bench host can isolate the port, and the clone holds exactly the validated commit, before
                        # the session counts as used. What the run leaves there besides the clone goes at the end.
                        synced: set[tuple[str, str]] = set()
                        for radio_id, place in places.items():
                            why = bench_host_problem(place.alias, place.port)
                            if not why and (place.alias, place.checkouts) not in synced:
                                stack.callback(remote.run, place.alias,
                                               ["rm", "-rf", "--", place.checkouts + "/." + name + ".out"], REMOTE_CALL_SECONDS)
                                why = sync_bench_checkout(self.cwd, place.alias, place.checkouts, name,
                                                          str((state.get("verdict") or {}).get("commit")))
                                synced.add((place.alias, place.checkouts))
                            if why:
                                result.update(status="BLOCKED", reason="The bench host of the radio"
                                              + ("" if radio_id == "default" else " `" + radio_id + "`") + ": " + why)
                                break
                    if result.get("status") != "BLOCKED":
                        revision, state = self.state.get()
                        state.update(radio_session=True)
                        self.put_state(revision, state)
                        result.update(status="PASS", reason="Radio checks passed")
                        if places:
                            result["host"] = True
                        keep = tuple(lock.handle.fileno() for lock in locks.values())
                        with deferred_signals() as cancel:
                            for radio_id, (port, _) in ports.items():
                                for check in [c for c in used if c["radio"] == radio_id]:
                                    if cancel.received:
                                        break
                                    out = self.artifacts / "rounds" / str(number) / "radio" / check["id"]
                                    if radio_id in places:
                                        run = run_bench_radio_check(places[radio_id], name, check, out)
                                    else:
                                        out.mkdir(parents=True, exist_ok=True)
                                        argv = [port if a == "{port}" else str(out) if a == "{out}" else a.replace("{out}", str(out))
                                                for a in check["argv"]]
                                        own = next(r["port_env"] for r in radios(policy) if r["id"] == radio_id)
                                        run = run_radio_command(argv, self.cwd, check.get("timeout_seconds", 600), port, keep,
                                                                secrets_for(policy, own), check_limits(policy))
                                    log = out / "log.txt"
                                    write_command_log(log, check["argv"], run["stdout"], run["stderr"])
                                    result["checks"].append({"id": check["id"], "radio": radio_id, "exit_code": run["exit_code"],
                                                             "timed_out": run["timed_out"], "writes": bool(check.get("writes")), "log": str(log),
                                                             "digest": digest_lines(run["stdout"] + "\n" + run["stderr"]) if run["exit_code"] else [],
                                                             **({"host": True} if radio_id in places else {})})
                                    if run["exit_code"] != 0:
                                        result.update(status="FAIL", reason="Radio check failed: " + check["id"])
                                        break  # never continue on a radio after a failure
                                    if run.get("copy_problem"):
                                        result.update(status="FAIL", reason="The outputs of radio check " + check["id"]
                                                      + " could not be copied back: " + run["copy_problem"])
                                        break
                                if result["status"] != "PASS" or cancel.received:
                                    break
                            if cancel.received:
                                result.update(status="CANCELLED", reason="The run was cancelled during the radio session; "
                                              "the running radio check finished first, with the radio locked")
                        for alias, checkouts in synced:
                            left = remote.run(alias, ["sh", "-c", STATUS_SCRIPT, "sh", checkouts + "/" + name], REMOTE_CALL_SECONDS)
                            if left["exit_code"] != 0 or left["stdout"].strip():
                                result.update(status="FAIL" if result["status"] == "PASS" else result["status"],
                                              reason=result["reason"] + "; a radio check changed the bench checkout, or its "
                                              "state could not be read")
                if changed(self.cwd):
                    self.clean_qa()
                    result.update(status="FAIL", reason=result["reason"] + "; a radio check changed the checkout")
        self.save("rounds/" + str(number) + "/radio.json", result)
        # The radio result completes the verdict: ready only when every radio requirement passed on the radio.
        revision, state = self.state.get()
        verdict = dict(state.get("verdict") or {})
        passed = {c["id"] for c in result["checks"] if c["exit_code"] == 0} if result["status"] == "PASS" else set()
        radio_reqs = [r for r in spec["requirements"] if str(r.get("verification", "")).startswith("radio:")]
        ok = result["status"] == "PASS" and all(r["verification"][6:] in passed for r in radio_reqs)
        verdict.update(ready=bool(verdict.get("ready")) and ok and result["commit"] == verdict.get("commit"), radio_pending=False,
                       radio={"status": result["status"], "checks": {c["id"]: c["exit_code"] for c in result["checks"]}},
                       reason=("Ready: " + validated_by(policy) + " and the radio session passed at " + self.head()[:12])
                       if ok else "Radio stage " + result["status"].lower() + ": " + result["reason"],
                       failing_radio=[{"id": c["id"], "log": c["log"], "digest": ends(c["digest"], 40)}
                                      for c in result["checks"] if c["exit_code"] != 0])
        state.update(verdict=verdict, stage="READY" if verdict["ready"] else "ESCALATED")
        self.put_state(revision, state)
        if result["status"] == "CANCELLED":
            raise ValueError(result["reason"])
        return {k: result[k] for k in ("round", "status", "reason")}

    # -- code review (issue #308): gates decide the scope, the lenses and what a finding is worth
    def validated(self, point: dict[str, Any], qa: dict[str, Any] | None) -> bool:
        """Whether the checkpoint and QA passed at HEAD. Every project check and oracle check must have run at this
        checkpoint. A checkpoint that ran none (the implementer was blocked or the commit was rejected) cannot make a
        candidate ready, whatever QA's file says: policy validation requires at least one check, so an empty record is
        never "nothing to check"."""
        ran = {c["id"] for c in point["checks"]}
        openspec = [{"id": OPENSPEC_CHECK}] if (self.context().get("openspec") or {}).get("present") else []
        return (all(c["id"] in ran for c in [*self.policy()["checks"], *oracle_checks(self.policy()), *openspec])
                and all(c["exit_code"] == 0 for c in point["checks"]) and not point["leaks"] and not point["markers"]
                and point["fixtures_unchanged"] and qa is not None and qa["status"] == "PASS"
                and qa["commit"] == self.head() and all(v in ("PASS", "PENDING") for v in qa["coverage"].values()))

    def round_record(self, number: int, name: str) -> Any:
        """A round's record in the artifacts, or None when the round wrote none."""
        path = self.artifacts / "rounds" / str(number) / name
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def review_start(self, data: dict[str, Any]) -> dict[str, Any]:
        """Decide whether this round's commit needs a review and write what the reviewers read: the run's own diff,
        never a PR, and on a later review the correction since the reviewed commit."""
        revision, state = self.state.get()
        number = state.get("round", 0)
        point = self.read("rounds/" + str(number) + "/checkpoint.json")
        if not self.validated(point, self.round_record(number, "qa.json")):
            return {"review": False, "reason": "The round is not validated"}
        review, head = state.get("review") or {}, self.head()
        last = review.get("last")
        if last and last["commit"] == head:
            return {"review": False, "reason": "Reviewed at this commit in round " + str(last["round"])}
        target = self.target()[1]

        def change(since: str) -> tuple[str, dict[str, list[list[int]]]]:
            return diff_ranges(self.cwd, own_change_tree(self.cwd, target, since, self.parent_head), head)

        patch, ranges = change(self.context()["base_sha"])

        def passed(findings: str | None, reason: str) -> dict[str, Any]:
            report = (last or {}).get("report")
            state["review"] = {**review, "open": None, "last": {"round": number, "commit": head, "kept": 0,
                                                                "report": report, "findings": findings}}
            self.put_state(revision, state)
            return {"review": False, "reason": reason}

        if not patch:
            return passed(None, "No change of the run's own to review")
        # One folder per reviewed commit: a round that is opened again never writes over the finished review whose
        # findings the state still names as open.
        folder = "rounds/" + str(number) + "/review/" + head[:12] + "/"
        files = {name: {"full": spans} for name, spans in ranges.items()}
        cursor = prior = delta = None
        if last:
            cursor, prior = last["commit"], last.get("findings")
            if execute(["git", "merge-base", "--is-ancestor", cursor, head], self.cwd)["exit_code"] != 0:
                raise ValueError("The reviewed commit " + cursor[:12] + " is not an ancestor of the candidate")
            delta, correction = change(cursor)
            if not delta and not last["kept"]:
                return passed(prior, "Nothing changed since the reviewed commit")
            for name, spans in correction.items():
                files.setdefault(name, {})["delta"] = spans
        index = self.save(folder + "diff.json", {"schema_version": 1, "commit": head, "cursor": cursor, "files": files})
        (self.artifacts / folder / "diff.patch").write_text(patch, encoding="utf-8")
        if cursor:
            (self.artifacts / folder / "delta.patch").write_text(delta, encoding="utf-8")
        # The implementer's reports since the reviewed commit: a declined finding is explained there, also when the
        # round that declined it did not pass.
        reports = [(self.round_record(n, "checkpoint.json") or {}).get("report") or {}
                   for n in range(last["round"] + 1 if last else 1, number + 1)]
        context = self.save(folder + "context.json", {
            "summaries": [r["summary"] for r in reports if r.get("summary")],
            "notes": [n for r in reports for n in r.get("notes") or []], "prior_findings": prior})
        forced = sorted({"code", *(f["lens"] for f in kept_findings(self.read(prior)))} if prior else {"code"})
        state["review"] = {**review, "open": {"round": number, "commit": head, "cursor": cursor, "prior": prior,
                                              "folder": folder, "forced": forced}}
        self.put_state(revision, state)
        none = "none: first review"
        return {"review": True, "round": number, "commit": head, "continuation": bool(cursor),
                "diff": str(self.artifacts / folder / "diff.patch"),
                "delta": str(self.artifacts / folder / "delta.patch") if cursor else none,
                "index": str(index), "prior": str(self.artifacts / prior) if prior else none, "context": str(context),
                **{lens: lens in forced for lens in REVIEW_LENSES},
                "reason": "Review of the correction since " + cursor[:12] if cursor else "Review of the run's change"}

    def open_review(self, key: str) -> tuple[int, dict[str, Any], dict[str, Any]]:
        """The state and the review of this round that is under way, with the step before this one done."""
        revision, state = self.state.get()
        current = (state.get("review") or {}).get("open") or {}
        if current.get("commit") != self.head() or current.get("round") != state.get("round") or key not in current:
            raise ValueError("No code review of this round at this commit reached this step")
        return revision, state, current

    def review_findings(self, data: dict[str, Any]) -> dict[str, Any]:
        """Collect the findings of the lenses that ran: those the gate forces and those the route agent picked. A
        finding must name a line of the reviewed diff: a new one on a later review a line of the correction. A refused
        finding keeps its reason codes and, when it has the fields of a finding, its file, line and text: only the
        run's artifacts hold them."""
        revision, state, current = self.open_review("forced")
        number, review, folder = current["round"], state["review"], current["folder"]
        current["lenses"] = [x for x in REVIEW_LENSES if x in current["forced"] or data["route"][x] is True]
        files = self.read(folder + "diff.json")["files"]
        full = {name: spans["full"] for name, spans in files.items() if "full" in spans}
        new = {name: spans["delta"] for name, spans in files.items() if "delta" in spans} if current["cursor"] else full
        earlier = {f["id"]: f for f in kept_findings(self.read(current["prior"]))} if current["prior"] else {}
        requirements = {r["id"] for r in self.approved()["requirements"]}
        findings, refused, answers = [], [], []
        serial = review.get("next", 1)
        for lens in current["lenses"]:
            report = data.get(lens)
            if not (isinstance(report, dict) and isinstance(report.get("findings"), list)
                    and isinstance(report.get("resolved"), list)):
                raise ValueError("The " + lens + " lens gave no findings; resume the run to repeat the review")
            # The code lens checks every earlier finding, the others their own.
            own = {key for key, f in earlier.items() if lens in ("code", f["lens"])}
            for position, item in enumerate(report["findings"], 1):
                taken, codes = (({}, ["shape"]) if position > REVIEW_LENS_FINDINGS else
                                review_finding(item, full, new, requirements, own))
                if codes:
                    # Only a known severity token is kept, so that a refused blocker shows as one.
                    severity = item.get("severity") if isinstance(item, dict) else None
                    refused.append({"lens": lens, "finding": position, "codes": codes,
                                    "severity": severity if severity in REVIEW_SEVERITIES else "unknown",
                                    **({"file": taken["file"], "line": taken["line"], "text": taken["text"]}
                                       if taken else {})})
                    continue
                findings.append({"id": "R" + str(serial), "lens": lens, "commit": current["commit"], **taken,
                                 "status": "note" if taken["severity"] == "note" else "open"})
                serial += 1
            closing, why = REVIEW_RESOLVED_KEYS
            answers += [{"id": x[closing], "lens": lens, "reason": str(x.get(why) or "")[:REVIEW_TEXT_MAX]}
                        for x in report["resolved"] if isinstance(x, dict) and x.get(closing) in own]
        raised = {f["prior"] for f in findings}
        resolved = [x for x in answers if x["id"] not in raised]
        closed = raised | {x["id"] for x in resolved}
        path = self.save(folder + "findings.json", {
            "schema_version": 1, "round": number, "commit": current["commit"], "findings": findings,
            "refused": refused, "resolved": resolved, "carried": [f for key, f in earlier.items() if key not in closed]})
        current["findings"] = folder + "findings.json"
        review["next"] = serial
        self.put_state(revision, state)
        blocking = sum(f["severity"] == "blocking" for f in findings)
        return {"verify": blocking > 0, "blocking": blocking, "notes": len(findings) - blocking,
                "refused": len(refused), "findings": str(path)}

    def review_gate(self, data: dict[str, Any]) -> dict[str, Any]:
        """Apply the verifiers' votes and finish the review of this commit. Archon skips this node when a route, lens
        or verifier node failed."""
        revision, state, current = self.open_review("findings")
        number, review, folder = current["round"], state["review"], current["folder"]
        record = self.read(current["findings"])
        record["findings"] = apply_review_votes(
            record["findings"], [data.get("votes" + str(n)) for n in range(1, REVIEW_VERIFIERS + 1)])
        self.save(current["findings"], record)
        kept = kept_findings(record)
        count = {status: sum(f["status"] == status for f in record["findings"])
                 for status in ("disproved", "pre_existing", "note")}
        lines = ["# Code review of round " + str(number), "", "Commit: " + current["commit"],
                 "Correction since: " + (current["cursor"] or "none: first review"),
                 "Lenses: " + ", ".join(current["lenses"])]
        for title, items in (("Kept", [f for f in record["findings"] if f["status"] == "kept"]),
                             ("Still open from earlier reviews", record["carried"]),
                             ("Disproved", [f for f in record["findings"] if f["status"] == "disproved"]),
                             ("Pre-existing", [f for f in record["findings"] if f["status"] == "pre_existing"]),
                             ("Notes", [f for f in record["findings"] if f["status"] == "note"])):
            lines += ["", "## " + title, "", *(["- " + review_line(f) for f in items] or ["none"])]
        lines += ["", "## Resolved", "",
                  *(["- " + x["id"] + " [" + x["lens"] + "] " + x["reason"] for x in record["resolved"]] or ["none"]),
                  "", "## Refused by the gate", "",
                  *(["- " + x["lens"] + " finding " + str(x["finding"]) + " (" + x["severity"] + "): "
                     + ", ".join(x["codes"])
                     + (" at " + x["file"] + ":" + str(x["line"]) + " " + x["text"] if "file" in x else "")
                     for x in record["refused"]] or ["none"])]
        report = self.artifacts / folder / "report.md"
        report.write_text("\n".join(lines) + "\n", encoding="utf-8")
        review.update(open=None, records=[*review.get("records", []), current["findings"]],
                      last={"round": number, "commit": current["commit"], "kept": len(kept), "report": str(report),
                            "findings": current["findings"]})
        self.put_state(revision, state)
        return {"kept": len(kept), "demoted": count["disproved"] + count["pre_existing"], "notes": count["note"],
                "refused": len(record["refused"]), "resolved": len(record["resolved"]),
                "carried": len(record["carried"]),
                "reason": "The review keeps " + str(len(kept)) + " blocking findings"}

    def review_request(self, state: dict[str, Any], kept: list[dict[str, Any]], report: str) -> dict[str, Any]:
        """The owner's question when blocking findings are kept at the review limit: its full text (review) and the
        parts of its ask (parts, for paths_ask)."""
        more = len(kept) - REVIEW_BRIEF_FINDINGS
        head = ("The code review keeps " + str(len(kept)) + " blocking findings at " + self.head()[:12] + " after "
                + str(state.get("review_rounds", 0)) + " review rounds.")
        answer = ("Approve, with or without text, for one more round that repairs them; your text goes to the "
                  "implementer. Reject to stop the run. Nothing is published while blocking findings are kept. Approval "
                  "does not authorize merging.")
        text = (head + "\n\n"
                + "\n".join("- " + review_line(f) for f in kept[:REVIEW_BRIEF_FINDINGS])
                + ("\n- and " + str(more) + " more" if more > 0 else "")
                + "\n\nReport: run artifact " + Path(report).relative_to(self.artifacts).as_posix()
                + "\n\n" + answer)
        return {"paths": [], "kind": "review", "review": text,
                "parts": {"decided": head + " " + answer, "summary": "", "why": [],
                          "counted": ["blocking findings", [review_line(f) for f in kept]]},
                "reason": "Needs the owner's decision about " + str(len(kept)) + " kept code review findings"}

    def paths_ask(self, pending: dict[str, Any]) -> str:
        """The owner's ask for an open path review (state pending_paths). Its full text, the artifact
        rounds/<n>/path-review.md, is published once (publish_ask_detail), also when a refused text asks again; the
        refusal comes first among the reasons."""
        parts = pending["ask"]
        published = self.publish_ask_detail(pending["artifact"], "rcf-deliver run " + self.order_id + ": the path "
                                            "review of round " + str(pending["round"]) + " waits for the owner's "
                                            "decision. Approve or reject in the run, not here.")
        return ask.ask_for(published, parts["decided"], [*filter(None, [pending.get("refused")]), *parts["why"]], [],
                           what="path review", summary=parts["summary"], counted=parts["counted"])

    def verdict(self, data: dict[str, Any]) -> dict[str, Any]:
        revision, state = self.state.get()
        number = state.get("round", 0)
        start = data.get("start") or {}
        if not start.get("allowed", True):
            result = {"round": number, "ready": False, "stop": True, "reason": start.get("reason", "Round limit exhausted")}
            state.update(stage="ESCALATED", verdict=result)
            self.put_state(revision, state)
            self.notice("verdict-" + str(number) + "-limit", "Round " + str(number) + ": stopped at the round limit",
                        stage="round", round=number, status="stop")
            return result
        if start.get("reask"):
            # The owner's text was refused: ask again, with the reason. No checkpoint ran in this iteration.
            pending = state.get("pending_paths") or {}
            state.update(stage="PATHS")
            self.put_state(revision, state)
            return {"round": number, "ready": False, "stop": False, "reason": str(start.get("reason") or "")[:600],
                    "ask": True, "paths_review": self.paths_ask(pending)}
        point = self.read("rounds/" + str(number) + "/checkpoint.json")
        qa = self.round_record(number, "qa.json")
        failing = [c for c in point["checks"] if c["exit_code"] != 0]
        radio_needed = bool(self.approved().get("radio_checks"))
        # Rounds validate the candidate against the project and the oracle. Radio requirements stay pending: the
        # radio session with the operator comes after the rounds, once.
        validated = self.validated(point, qa)
        review = (state.get("review") or {}).get("last") or {}
        if validated and review.get("commit") != self.head():
            raise ValueError("The candidate at " + self.head()[:12] + " has no finished code review")
        # Findings the last review kept stay open, also through rounds that do not pass, until a review closes them.
        kept = kept_findings(self.read(review["findings"])) if review.get("kept") else []
        review_kept = validated and bool(kept)
        ready = validated and not review_kept
        # Evidence binds to the candidate as merged with the target. A target that advanced during the round (for
        # example a stacked parent PR that was merged) needs a sync round: merge it and validate again.
        target = self.target()[1] if ready else None
        moved = ready and execute(["git", "merge-base", "--is-ancestor", target, "HEAD"], self.cwd)["exit_code"] != 0
        # The owner approved a scope. The files this run changed in its own commits (after base_sha, not from the
        # target), merge commits included, must stay inside affected_paths.
        own = self.own_files(target) if ready and not moved else []
        outside = sorted(n for n in own if not matches(n, self.approved().get("affected_paths", [])))
        # A candidate needs a commit of its own. When every requirement already passes at the base, there is
        # nothing to publish: a PR without commits cannot be opened.
        unchanged = ready and not moved and not self.ahead(self.publication_base(target))
        # Every commit this run made must carry the automation signature. A commit without one cannot be repaired:
        # the gates never rewrite history.
        unsigned = self.unverified(target) if ready and not moved else []
        ready = ready and not moved and not outside and not unchanged and not unsigned
        # Out-of-scope files of a round that is not ready (issue #155): the next round's brief names them and a blocked
        # request includes them, so the implementer reverts them or the owner decides about every extra path at once.
        # Only a ready round asks the owner about them and stops for them.
        drift = outside or ([] if ready else self.scope_drift())
        blocked_now = bool(point.get("blocked"))
        blocked_again = blocked_now and bool((state.get("verdict") or {}).get("blocked"))
        why = str((point.get("report") or {}).get("summary") or "no reason given")[:600]
        syncs = state.get("sync_rounds", 0)
        rejected = point.get("commit_rejected")
        # QA's problems count too: a QA retry that fails for a new reason (a test now refused instead of missing) is
        # progress, and the next retry gets that reason. The same problems again are no progress. The signature only
        # counts at the same commit, so a failing check counts by id and exit code: its output can differ there by
        # build-cache lines or the order of parallel jobs only (issue #176).
        signature = sha({"checks": sorted((c["id"], c["exit_code"]) for c in failing), "commit_rejected": rejected,
                         "qa": sorted((qa or {}).get("coverage", {}).items()), "defects": len((qa or {}).get("defects", [])),
                         "qa_problems": sorted(str(p) for p in (qa or {}).get("problems", []))})
        # What the checkpoint kept out of the commit: files the leak filter withheld (with reason codes) and files the
        # gate reverted. A round that loses something the previous round did not lose is not "no progress": the
        # implementer has not seen that reason yet.
        withheld = sorted([["withheld", x["file"], "/".join(x["reasons"])] for x in point["leaks"]]
                          + [["reverted", name, ""] for name in point["reverted"]])
        withheld_new = [w for w in withheld if w not in (state.get("last_withheld") or [])]
        repeated = (not ready and not moved and not blocked_now and signature == state.get("last_signature")
                    and point["commit"] == (state.get("verdict") or {}).get("commit") and not withheld_new)
        blocked = qa is not None and qa["status"] == "BLOCKED"
        qa_retry = (qa is not None and qa["status"] == "QA_DEFECT" and not failing and not point["leaks"]
                    and not point["markers"] and point["fixtures_unchanged"])
        retries = state.get("qa_retries", 0)
        if qa_retry:
            exhausted = retries >= self.policy().get("max_qa_retries", 2)
        else:
            exhausted = number - rounds_outside_max_rounds(state) >= self.policy().get("max_rounds", 4)
        if moved:
            exhausted = syncs >= SYNC_ROUNDS
        if review_kept:
            exhausted = False  # max_review_rounds bounds these rounds, not max_rounds
        review_limit = review_kept and state.get("review_rounds", 0) >= self.policy().get("max_review_rounds", 2)
        untested = [str(p)[len("no test for "):].split(";")[0] for p in (qa or {}).get("problems", [])
                    if str(p).startswith("no test for ")]
        only_untested = qa_retry and not qa["stray"] and len(untested) == len(qa["problems"])
        ask = self.path_request(state, outside, point, unsigned, drift) if not ready and not blocked else None
        if review_limit and state.get("review_asks", 0) < REVIEW_ASKS:
            ask = self.review_request(state, kept, review["report"])
            state["review_asks"] = state.get("review_asks", 0) + 1
        if ask:
            # The owner decides about the extra paths at the next wait; the work stays. Nothing else stops this round.
            exhausted = repeated = blocked_again = False
        stop = (ready or blocked or repeated or exhausted or (bool(outside) and not ask) or blocked_again or unchanged
                or bool(unsigned) or (review_limit and not ask))
        review_repair = review_kept and not stop and not ask
        reason = (("Validated: " + validated_by(self.policy()) + " passed at " + self.head()[:12]
                   + ("; the radio session comes next" if radio_needed else "")) if ready else
                  "QA is blocked: " + str(qa.get("blocked_reason")) if blocked else
                  ask["reason"] if ask else
                  ("Changes outside the approved affected_paths: " + ", ".join(outside[:10])
                   + (" and " + str(len(outside) - 10) + " more" if len(outside) > 10 else "")
                   + ". The owner decides: continue with a new run from this branch whose specification lists them")
                  if outside else
                  UNSIGNED + ", ".join(c[:12] for c in unsigned[:10]) + ". They are never published. The owner checks "
                  "the signing identity and decides about this branch" if unsigned else
                  UNCHANGED + ". The requirements already pass there. Change the request, or close the order" if unchanged else
                  "The implementer was blocked twice and changed nothing: " + why if blocked_again else
                  "The implementer was blocked and changed nothing: " + why + ". The next round gets this reason" if blocked_now and not exhausted else
                  ("The code review still keeps " + str(len(kept)) + " blocking findings after "
                   + str(state.get("review_rounds", 0)) + " review rounds") if review_limit else
                  "No progress since the previous round" + (": " + REJECTED[0].lower() + REJECTED[1:] + " again, for the same reason"
                                                            if rejected else "")
                  + (". The leak filter withheld the same files again: " + withheld_text(point["leaks"]) if point["leaks"] else "")
                  + (". The gate reverted the same files again: " + ", ".join(point["reverted"][:10]) if point["reverted"] else "")
                  if repeated else
                  ("The code review kept " + str(len(kept)) + " blocking findings at " + self.head()[:12]
                   + "; the next round repairs them") if review_repair else
                  ("The target kept advancing after " + str(syncs) + " sync rounds; start a new run from this branch"
                   if exhausted else
                   # Files outside the scope: the round is not validated, and the implementer must act (issue #175).
                   ("Checks and QA passed at " + self.head()[:12] + ", but files outside the approved affected_paths "
                    "changed: " + ", ".join(drift[:10]) + (" and " + str(len(drift) - 10) + " more" if len(drift) > 10 else "")
                    + ". The target advanced: the next round merges it, and the implementer reverts the files or asks "
                    "for them") if drift else
                   "Validated at " + self.head()[:12] + ", but the target advanced; the next round "
                   "merges it and validates again") if moved else
                  ("QA retry limit exhausted" if qa_retry else "Round limit exhausted") if exhausted else
                  "QA did not test " + ", ".join(untested) + "; QA runs again without a new implementation" if only_untested else
                  "QA tests went stale after the target merge (" + ", ".join(t["id"] for t in qa["stale_after_sync"])
                  + "); QA runs again without a new implementation" if qa_retry and (qa or {}).get("stale_after_sync") else
                  "QA's own tests were invalid; QA runs again without a new implementation" if qa_retry else
                  REJECTED + ". The next round gets its message" if rejected else
                  "QA did not pass: qa_setup failed at this commit (" + ", ".join(qa["setup_failed"][:10]) + ")"
                  if (qa or {}).get("setup_failed") else "Repair needed")
        result = {"round": number, "commit": self.head(), "ready": ready, "stop": stop, "reason": reason,
                  "radio_pending": ready and radio_needed,
                  "failing_checks": [{"id": c["id"], "log": c["log"], "digest": c["digest"]} for c in failing],
                  "failing_tests": [t["id"] for t in (qa or {}).get("tests", []) if t["exit_code"] != 0],
                  # What failed, without QA's files (issue #133): the implementer cannot see .factory-qa/.
                  "qa_failures": [{"id": t["id"], "requirement_ids": t["requirement_ids"], "output": tail(t.get("output", ""), 800)}
                                  for t in (qa or {}).get("tests", []) if t["exit_code"] != 0][:6],
                  "uncovered": [k for k, v in (qa or {}).get("coverage", {}).items() if v != "PASS"],
                  "qa_defects": (qa or {}).get("defects", [])[:10], "qa_problems": (qa or {}).get("problems", []),
                  "reverted": point["reverted"], "leaks": point["leaks"],
                  "fixtures_unchanged": point["fixtures_unchanged"], "outside_scope": drift, "blocked": blocked_now,
                  "unchanged": unchanged, "unsigned_commits": unsigned, "commit_rejected": rejected,
                  "ask": bool(ask), "ask_paths": ask["paths"] if ask else [], "review_repair": review_repair,
                  "review_findings": [{k: f[k] for k in ("id", "lens", "commit", "file", "line", "requirement", "text")}
                                      for f in kept[:REVIEW_BRIEF_FINDINGS]]}
        self.save("rounds/" + str(number) + "/verdict.json", result)
        result.update(qa_retry=qa_retry, target_moved=moved)
        compact = {k: result[k] for k in ("round", "commit", "ready", "stop", "reason", "failing_tests", "uncovered",
                                           "reverted", "fixtures_unchanged", "qa_retry", "target_moved", "outside_scope",
                                           "blocked", "commit_rejected", "review_repair", "review_findings")}
        compact["qa_problems"] = [str(p)[:300] for p in result["qa_problems"][:10]]
        compact["qa_failures"] = result["qa_failures"]
        compact["failing_checks"] = [{"id": c["id"], "log": c["log"], "digest": ends(c["digest"], 40)} for c in failing]
        compact["radio_pending"] = result["radio_pending"]
        compact["markers"] = point["markers"]
        # File, reason codes, line numbers and the local copy, never the matched text: the next round needs to know
        # what to remove and where.
        compact["leaks"] = [{k: x[k] for k in ("file", "reasons", "lines", "copy") if k in x} for x in point["leaks"]]
        compact["qa_defects"] = [str(d)[:300] for d in result["qa_defects"]]
        compact["implementer_notes"] = (point.get("report") or {}).get("notes") or []
        pending = None
        if ask:
            artifact = "rounds/" + str(number) + "/path-review.md"
            (self.artifacts / artifact).write_text(ask["review"] + "\n", encoding="utf-8")
            pending = {"round": number, "paths": ask["paths"], "kind": ask["kind"], "ask": ask["parts"],
                       "artifact": artifact, "why": why}
        state.update(stage="READY" if ready else "ESCALATED" if stop else "PATHS" if ask else "REPAIR", verdict=compact,
                     last_signature=signature, last_withheld=withheld, pending_paths=pending)
        self.put_state(revision, state)
        status = "ready" if ready else "stop" if stop else "paths" if ask else "sync" if moved else "repair"
        self.notice("verdict-" + str(number) + "-" + result["commit"][:12] + "-" + status, "Round " + str(number) + ": " + (
            "candidate ready" + ("; the radio session comes next" if result["radio_pending"] else "") if ready else
            "stopped without a ready candidate" if stop else
            "kept code review findings need the owner's decision" if ask and ask["kind"] == "review" else
            "paths outside the specification need the owner's approval" if ask else
            "the code review kept " + str(len(kept)) + " blocking findings" if review_repair else
            "validated, but the target advanced; the next round merges it" if moved else
            "repair needed (" + str(len(failing)) + " failing checks, " + str(len(result["failing_tests"]))
            + " failing QA tests)"), stage="round", round=number, status=status)
        return {k: result[k] for k in ("round", "ready", "stop", "reason")} | {
            "ask": bool(ask), "paths_review": self.paths_ask(pending) if pending else ""}

    def own_files(self, target: str) -> list[str]:
        """The files this run changed, over its own commits: the commits after base_sha that the target does not
        have, and only files the candidate still changes against its merge base with the target. A commit with one
        parent changed the files in which it differs from that parent. A merge commit of the
        run merges the target, and the checkpoint commits the implementer's work of that round inside it. So the gate
        merges the two parents again, without a checkout. The merge commit changed every file in which it differs
        from that plain merge, and every file that the plain merge leaves in conflict. A file that only the target
        changed is the same in both and does not count; the files of a stacked parent or a carried branch are older
        than base_sha, and those of a stack parent merged by squash or rebase are excluded (parent_head). Fails closed
        when the plain merge cannot be computed."""
        log = git(self.cwd, "log", "--format=%H %P", "HEAD", "^" + self.context()["base_sha"], "^" + target,
                  *self.not_parent())
        names: set[str] = set()
        for commit, *parents in (line.split() for line in log.splitlines() if line.strip()):
            if len(parents) == 2:
                again = execute(["git", "--attr-source=" + target, "merge-tree", "--write-tree", "--name-only",
                                 "--no-messages", "-z", *parents], self.cwd)
                tree, *conflicted = again["stdout"].split("\0")
                if again["exit_code"] not in (0, 1) or not re.fullmatch(r"[0-9a-f]{40,64}", tree):
                    raise ValueError("The scope of the merge commit " + commit[:12] + " cannot be checked: git merge-tree "
                                     "--write-tree failed (it needs git 2.40 or newer)")
                names.update(x for x in conflicted if x)
                parents = [tree]
            # A commit with more than two parents is not a merge the gates make: every file that differs from any
            # parent counts. A commit without a parent changed every file it has.
            for other in parents or [git(self.cwd, "hash-object", "-t", "tree", "/dev/null")]:
                diff = execute(["git", "diff", "--name-only", "--no-renames", "-z", other, commit], self.cwd)
                if diff["exit_code"] != 0:
                    raise ValueError("The scope of the commit " + commit[:12] + " cannot be checked: git diff failed")
                names.update(x for x in diff["stdout"].split("\0") if x)
        # Only files the candidate still changes count: a later commit of the run may have reverted one (issue #165).
        # The three-dot diff runs from the merge base of the target and HEAD, as the PR shows it; a reverted file equals
        # its merge-base version there.
        still = execute(["git", "diff", "--name-only", "--no-renames", "-z", target + "...HEAD"], self.cwd)
        if still["exit_code"] != 0:
            raise ValueError("The scope cannot be checked: git diff against the merge base with the target failed")
        return sorted(names & {x for x in still["stdout"].split("\0") if x})

    def scope_drift(self) -> list[str]:
        """Files the run's own commits changed outside the approved affected_paths, in a round that is not ready. Empty
        when they cannot be computed: only a ready round must fail closed on them."""
        try:
            own = self.own_files(self.target()[1])
        except (ValueError, subprocess.SubprocessError):
            return []
        return sorted(n for n in own if not matches(n, self.approved().get("affected_paths", [])))

    def path_request(self, state: dict[str, Any], outside: list[str], point: dict[str, Any],
                     unsigned: list[str], drift: list[str] | None = None) -> dict[str, Any] | None:
        """Paths outside the approved scope that the owner may approve, so the run continues with its work: files a
        round changed (everything else passed), or paths a blocked implementer named. None when the owner cannot
        approve them here: protected paths, safety paths of an order without them, or the approvals are used up."""
        report = point.get("report") or {}
        spec, policy = self.approved(), self.policy()
        if outside and not unsigned:
            paths, kind = outside, "outside"
        elif point.get("blocked"):
            # Any blocked round is a question to the owner. Paths the implementer needs outside the scope are part of
            # it; without them it is a question that the owner answers with text.
            needed = (sorted({str(p).strip() for p in report["needed_paths"] if str(p).strip()})
                      if isinstance(report.get("needed_paths"), list) else [])
            # Files earlier rounds already changed outside the scope join the request (issue #155), when the owner may
            # approve them here; the others stay in the brief and stop the run at the first ready round.
            approvable = [p for p in drift or [] if not overlapping([p], policy.get("protected_paths", []))
                          and (spec.get("safety") or not overlapping([p], policy.get("safety_paths", [])))]
            paths = sorted({p for p in needed if not matches(p, spec.get("affected_paths", []))} | set(approvable))
            kind = "blocked"
        else:
            return None
        if kind == "blocked" and not paths:
            if state.get("blocked_answers", 0) >= BLOCKED_QUESTIONS:
                return None
        elif (not paths or len(paths) > 50 or len(state.get("path_approvals") or []) >= PATH_APPROVALS
                or any(p.startswith("/") or "\\" in p or any(s in ("", ".", "..") for s in p.split("/")) for p in paths)
                or overlapping(paths, policy.get("protected_paths", []))
                or (not spec.get("safety") and overlapping(paths, policy.get("safety_paths", [])))):
            return None
        listed = "\n".join("- " + p for p in paths)
        if kind == "outside":
            head = ("Round " + str(state.get("round")) + " changed files outside the approved affected_paths. Every "
                    "check and independent QA passed at " + self.head()[:12] + ".")
            answer = ("Approve to add these paths to the order's affected_paths; the run continues and keeps its work. "
                      "Reject to stop the run. Approval does not authorize merging.")
            review = head + "\n\n" + listed + "\n\n" + answer
            parts = {"decided": head + " " + answer, "summary": "", "why": [], "counted": ["paths", paths]}
            reason = "Needs the owner's approval for files outside the approved affected_paths: " + ", ".join(paths[:10])
        else:
            notes = [str(n)[:300] for n in report.get("notes") or []][:10]
            head = ("The implementer stopped" + ("; its work so far is committed at " + self.head()[:12]
                                                 if point.get("committed") else " and changed nothing") + ".")
            summary = "Its reason: " + str(report.get("summary") or "no reason given")[:1500]
            answer = (("Approving adds these paths to the order's affected_paths. " if paths else "")
                      + "Approve with text to give the implementer an answer or a decision; the next round works with it"
                      + (". " if paths else " (an approval without text does not answer a question and is refused). ")
                      + "Reject to stop the run. Approval does not authorize merging.")
            review = (head[:-1] + ". " + summary
                      + ("\n\nNotes:\n" + "\n".join("- " + n for n in notes) if notes else "")
                      + ("\n\nThe change needs files outside the approved affected_paths:\n" + listed if paths else "")
                      + "\n\n" + answer)
            parts = {"decided": head + " " + answer, "summary": summary, "why": notes,
                     "counted": ["paths needed outside affected_paths", paths] if paths else None}
            reason = ("The implementer needs the owner's approval for paths outside affected_paths: " + ", ".join(paths[:10])
                      if paths else "The implementer is blocked and needs the owner's answer: "
                      + str(report.get("summary") or "no reason given")[:300])
        return {"paths": paths, "kind": kind, "review": review, "parts": parts, "reason": reason}

    # -- publication
    def publish(self, data: dict[str, Any]) -> dict[str, Any]:
        """Push the signed candidate and open a PR. Never force, never the target branch, never a merge."""
        _, state = self.state.get()
        verdict, policy, spec = state.get("verdict") or {}, self.policy(), self.approved()
        if not verdict.get("ready") or verdict.get("commit") != self.head() or changed(self.cwd):
            raise ValueError("No ready verdict for the current commit")
        ref, target = self.target()
        if not self.ahead_of_target():
            raise ValueError("The target advanced after the last round; start a new run from this branch")
        mode, remote = policy.get("publication", "pull-request"), policy.get("target_remote", "origin")
        branch = git(self.cwd, "rev-parse", "--abbrev-ref", "HEAD")
        base = ref.removeprefix("refs/remotes/" + remote + "/").removeprefix("refs/heads/")
        if branch in ("HEAD", base, policy.get("target_branch", "main")):
            raise ValueError("Refusing to publish from " + branch)
        if mode == "pull-request" and not self.on_remote(remote, base):
            # The run built on a local branch that was never published (target_ref of an earlier, unpublished run).
            # The PR then goes to the target branch and carries that branch's commits too; all of them are scanned.
            fallback = policy.get("target_branch", "main")
            if not self.on_remote(remote, fallback):
                raise ValueError("Neither " + base + " nor " + fallback + " is on " + remote + "; nothing was pushed")
            # target() fetched the target branch into this ref in this action already; the same fetch is not repeated.
            tracking = "refs/remotes/" + remote + "/" + fallback
            fetched = self.fetch_branch(remote, fallback, tracking, 120)
            if fetched["exit_code"] != 0:
                raise ValueError("Fetching " + fallback + " failed: " + fetched["stderr"][:300])
            planned = self.context().get("pr_base") or {}
            if planned.get("branch") == base and not planned.get("carried"):
                # Planned as the PR base at the start, so it was on the remote then: merged since, or stop.
                self.parent_merged(ref, base, tracking)
            base, target = fallback, git(self.cwd, "rev-parse", "--verify", tracking + "^{commit}")
        if not self.ahead(target if mode == "pull-request" else self.publication_base(target)):
            raise ValueError(UNCHANGED + "; nothing was pushed")
        unsigned = self.unverified(target)
        if unsigned:
            raise ValueError(UNSIGNED + ", ".join(c[:12] for c in unsigned[:10]) + "; nothing was pushed")
        body = self.pr_body(spec, verdict, base)
        title = spec["commit_message"]
        commits = git(self.cwd, "log", "--format=%s%n%b", target + "..HEAD")
        leaks = leakguard.scan_outbound({"title": title, "body": body, "commits": commits}, self.terms(), self.allow(),
                                         self.literals())
        result = {"status": "NOT_PUBLISHED", "mode": mode, "branch": branch, "base": base, "commit": self.head(),
                  "target_sha": target, "pr_url": None, "leaks": leaks}
        if leaks:
            self.save("publication.json", result)
            raise ValueError("Outbound text failed the leak filter (" + ", ".join(
                x["field"] + ": " + "/".join(x["reasons"]) for x in leaks) + "); nothing was pushed")
        (self.artifacts / "pr-body.md").write_text(body, encoding="utf-8")
        # A run that continues an open PR's branch (for example to bring it up to date) updates that PR.
        # open_pr() also proves the repository and the account of the forge calls, before anything is pushed.
        existing = self.open_pr(branch, remote) if mode == "pull-request" else None
        if existing and existing.get("baseRefName") != base:
            raise ValueError("An open PR for " + branch + " goes to " + str(existing.get("baseRefName")) + ", not to "
                             + base + "; nothing was pushed")
        if existing and existing.get("isDraft") is False:
            # A push starts the checks again: a ready PR goes back to draft first. The ci gate marks it ready once its
            # checks have passed (issue #203).
            self.set_draft(result, existing)
        if mode == "none":
            result["status"] = "KEPT_LOCAL"
        else:
            host, problem = forge_remote_problem(self.cwd, remote)
            if problem:
                raise ValueError(problem + "; nothing was pushed")
            push = forge_execute(["git", "push", remote, self.head() + ":refs/heads/" + branch], self.cwd, timeout=300,
                                 host=host)
            if push["exit_code"] != 0:
                raise ValueError("Push failed: " + push["stderr"][:300])
            result["status"] = "PUSHED"
        if existing:
            result["pr_url"] = existing.get("url")
            marker = "<!-- rcf-publish " + self.order_id + " -->"  # one comment per run, also when publish runs again
            try:
                forge_call(self.cwd, existing["ref"]["repo"], "comment.upsert",
                           {"ref": existing["ref"], "marker": marker, "body": marker + "\n\n" + body})
            except ValueError as exc:
                self.save("publication.json", result)
                raise ValueError("Pushed, but commenting on PR #" + str(existing["number"]) + " failed: "
                                 + str(exc)[:300]) from None
            result["status"] = "PR_UPDATED"
            result.setdefault("draft", existing.get("isDraft") is not False)
        elif mode == "pull-request":
            # Every PR opens as a draft and stays one here. The ci gate marks it ready (issue #203).
            try:
                repo = forge_repository(self.cwd, remote)
                opened = forge_call(self.cwd, repo, "pr.create", {"repo": repo, "headRepo": repo, "head": branch,
                                    "headRevision": self.head(), "base": base, "title": title, "body": body,
                                    "draft": True})
                result.update(status="PR_OPEN", pr_url=opened["pr"]["url"], draft=True)
            except ValueError as exc:
                self.save("publication.json", result)
                raise ValueError("Pushed, but opening the PR failed: " + str(exc)[:300]) from None
        # The ci gate runs only for a PR the operator could merge: its base is the target branch.
        result["ci_due"] = (result["status"] in ("PR_OPEN", "PR_UPDATED")
                            and base == policy.get("target_branch", "main"))
        self.save("publication.json", result)
        self.update(stage="PUBLISHED", publication={k: result.get(k) for k in ("status", "branch", "base", "commit", "pr_url",
                                                                             "draft")})
        self.notice("published", {"PR_OPEN": "Opened ", "PR_UPDATED": "Updated "}.get(result["status"], "Pushed ")
                    + ("draft PR " if result.get("draft") else "PR " if result.get("pr_url") else "branch ")
                    + str(result.get("pr_url") or result["branch"]), stage="publish", status=result["status"].lower())
        # Only a newly opened PR counts. An update of an open PR (PR_UPDATED), a plain push (PUSHED) and KEPT_LOCAL open
        # none, so a later run on the same change does not count it again.
        return {**result, "metrics": metric_records({"rcf.deliver_prs_opened": int(result["status"] == "PR_OPEN")})}

    def set_draft(self, result: dict[str, Any], existing: dict[str, Any]) -> None:
        """Put a ready PR back to draft. When the forge cannot, the PR keeps its state and publication.json records
        the error; the ci gate tries again when its checks have not passed."""
        try:
            set_pr_draft(self.cwd, existing["ref"], True)
            result["draft"] = True
        except ValueError as exc:
            result.update(draft=False, draft_error=str(exc)[:300])

    def ci(self, data: dict[str, Any]) -> dict[str, Any]:
        """Wait for the project's checks of the published commit, then mark the PR ready only when pr_ready says so
        (issue #203): settle_pr_ready, for at most ci_wait_seconds. Anything else leaves the PR a draft, and puts a
        ready PR back to draft. The node passes in every case: a red CI is the project's news, not a failed run.
        publication.json and the run state get the outcome; one notice names the checks."""
        policy = self.policy()
        target, require = policy.get("target_branch", "main"), policy.get("ci_checks", True)
        wait = policy.get("ci_wait_seconds", CI_WAIT_DEFAULT)
        try:
            saved = self.read("publication.json")
        except (OSError, ValueError):
            saved = {}
        url, commit = saved.get("pr_url"), saved.get("commit")
        verdict: dict[str, Any] = {"ready": False, "state": "SKIPPED", "reasons": ["no-publication"], "failed": [],
                                   "unfinished": []}
        draft = saved.get("draft")
        if saved.get("ci_due") is True and isinstance(url, str) and url and isinstance(commit, str):
            settled = settle_pr_ready(self.cwd, url, target, commit, require, wait, self.clock, self.sleep)
            verdict = settled["verdict"]
            if settled["draft"] is not None:
                draft = settled["draft"]
                saved.pop("draft_error", None)
                if settled["draft_error"]:
                    saved["draft_error"] = settled["draft_error"]
        ci = {"status": verdict["state"], "failed": check_names(verdict["failed"]),
              "unfinished": check_names(verdict["unfinished"]),
              "reasons": verdict["reasons"]}
        saved.update(draft=draft, ci=ci)
        if saved.get("pr_url"):
            self.save("publication.json", saved)
            _, state = self.state.get()
            self.update(publication={**(state.get("publication") or {}), "draft": draft, "ci": ci})
        failed = "Checks failed, " if "checks-failed" in ci["reasons"] else ""  # RED also means conflict or label
        # draft is what the PR is now: a refused draft change (draft_error) leaves it as it was.
        stays = "PR stays a draft: " if draft is not False else "PR is still ready for review: "
        words = {"GREEN": "Checks passed, " + ("PR marked ready: " if draft is False else
                                               "but the PR could not be marked ready and stays a draft: "),
                 "RED": failed + stays, "PENDING": "Checks not finished after " + str(wait) + " s, " + stays,
                 "UNREADABLE": "Checks could not be read, " + stays, "SKIPPED": "Checks not read, " + stays}
        text = words[ci["status"]] + str(url or saved.get("branch"))
        for label, items in (("Failed", ci["failed"]), ("Unfinished", ci["unfinished"])):
            if items:
                text += ". " + label + ": " + ", ".join(items)
        if "conflict" in ci["reasons"]:
            text += ". The PR conflicts with " + target
        if "conflict-label" in ci["reasons"]:
            text += ". The PR has the label " + CONFLICT_LABEL + ": resolve what its comment names, then remove it"
        self.notice("ci", text, stage="ci", status=ci["status"].lower())
        return {"status": ci["status"], "draft": draft, "failed": ci["failed"], "unfinished": ci["unfinished"],
                "reasons": ci["reasons"]}

    def ahead(self, base: str) -> int:
        """The candidate's commits that the base does not have. A merge commit does not count by itself: a merge of
        the target brings nothing of the run's own. When no other commit exists, a candidate whose tree differs from
        the merge base still has work, such as a conflict resolution inside a merge commit. The commits of a stack
        parent merged by squash or rebase (parent_head) are not the run's."""
        own = int(git(self.cwd, "rev-list", "--count", "--no-merges", base + "..HEAD", *self.not_parent()))
        if own:
            return own
        return int(execute(["git", "diff", "--quiet", base + "...HEAD"], self.cwd)["exit_code"] != 0)

    def not_parent(self) -> list[str]:
        """The git revision arguments that leave out a stack parent the forge reported merged."""
        return ["^" + self.parent_head] if self.parent_head else []

    def publication_base(self, target: str) -> str:
        """The commit a publication compares the candidate with: the target, or the freshly fetched target branch
        when the run builds on a branch that exists only here and the PR carries that branch's commits."""
        policy = self.policy()
        if not (self.context().get("pr_base") or {}).get("carried"):
            return target
        return self.resolve_ref(policy, "refs/remotes/" + policy.get("target_remote", "origin") + "/"
                                + policy.get("target_branch", "main"))

    def refuse_dropping_own_pr(self, policy: dict[str, Any], resolved: str) -> None:
        """A run on the branch of an open PR (an adopted run) continues that PR: publish pushes to it without force. A
        target_ref that does not contain the branch's commits would drop them, and that push could never succeed. Stop
        before any agent starts. Without target_ref the run continues the PR on its own (stack_parent)."""
        if policy.get("publication", "pull-request") != "pull-request":
            return
        if execute(["git", "merge-base", "--is-ancestor", "HEAD", resolved], self.cwd)["exit_code"] == 0:
            return
        own = self.own_pr(policy)
        if own:
            raise ValueError("This run's branch has open PR #" + str(own.get("number")) + ", and target_ref does not "
                             "contain its commits: they would be dropped and the push to the PR could not succeed. Start "
                             "the run without target_ref to continue that PR, or start a fresh run (not adopted) to build "
                             "on target_ref")

    def own_pr(self, policy: dict[str, Any]) -> dict[str, Any] | None:
        """The open PR of the current branch, if any. A branch that is not on the remote has none: the forge is not
        asked."""
        branch, remote = git(self.cwd, "rev-parse", "--abbrev-ref", "HEAD"), policy.get("target_remote", "origin")
        return self.open_pr(branch, remote) if self.on_remote(remote, branch) else None

    def open_pr(self, branch: str, remote: str) -> dict[str, Any] | None:
        """The open PR whose head is this branch of the repository, if any; a fork's branch is another head. Fails
        closed when the forge cannot be asked."""
        try:
            repo = forge_repository(self.cwd, remote)
            found = forge_call(self.cwd, repo, "pr.view", {"selector": {
                "kind": "head", "repo": repo, "headRepo": repo, "head": branch, "state": "open"}})
            if found is None:
                return None
            pr = found["pr"]
            return {"number": pr["number"], "url": pr["url"], "baseRefName": pr["base"], "isDraft": pr["is_draft"],
                    "ref": {"repo": repo, "number": pr["number"]}}
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError("The open PR of " + branch + " could not be read; nothing was pushed: "
                             + str(exc)[:300]) from None

    def on_remote(self, remote: str, branch: str) -> bool:
        """Whether the branch is on the remote. A remote that cannot be asked is an error, never a no."""
        listed = forge_execute(["git", "ls-remote", "--exit-code", "--heads", remote, "refs/heads/" + branch], self.cwd, timeout=60)
        if listed["exit_code"] not in (0, 2):  # 2: --exit-code found no such branch
            raise ValueError("The remote " + remote + " could not be asked for the branch " + branch + ": "
                             + listed["stderr"].strip()[:300])
        return listed["exit_code"] == 0

    def pr_body(self, spec: dict[str, Any], verdict: dict[str, Any], base: str) -> str:
        context = self.context()
        qa = self.read("rounds/" + str(verdict["round"]) + "/qa.json")
        point = self.read("rounds/" + str(verdict["round"]) + "/checkpoint.json")
        # The trailers the run's commits carry (issues #187, #188), from every round that committed.
        trailers: list[str] = []
        for number in range(1, verdict["round"] + 1):
            try:
                trailers += [t for t in self.read("rounds/" + str(number) + "/checkpoint.json").get("trailers") or []
                             if t not in trailers]
            except (OSError, ValueError):
                continue
        # publish needs a ready verdict, so every check that failed on the base commit passes at the candidate.
        repaired = (self.state.get()[1].get("baseline") or {}).get("failed") or []
        lines = [str(spec.get("summary", "")), "", "| Requirement | Implements | Verified by | Result |", "|---|---|---|---|"]
        lines += ["| " + r["id"] + " | " + ", ".join(r["spec_refs"]) + " | " + r["verification"] + " | "
                  + coverage_after_radio(qa["coverage"].get(r["id"], "?"), r, verdict) + " |" for r in spec["requirements"]]
        lines += ["", "**Checks at `" + verdict["commit"][:12] + "`:** " + ", ".join(
            c["id"] + (" (oracle " + str(c["oracle"]) + ")" if c["oracle"] else "") + " ✓" for c in point["checks"]),
            *([openspec_line(point["openspec"])] if "openspec" in point else []),
            *(["**Repaired baseline checks:** " + ", ".join("`" + c + "`" for c in repaired) + ": failed at the base "
               "commit `" + context["base_sha"][:12] + "`, pass at `" + verdict["commit"][:12] + "`."] if repaired else []),
            "**Independent QA:** " + str(len(qa["tests"])) + (" test" if len(qa["tests"]) == 1 else " tests")
            + " written from the specification, all passed.",
            *self.review_summary(),
            *(["**Oracle checks:** " + ", ".join(c["id"] for c in point["checks"] if c["oracle"]) + " passed"]
              if any(c["oracle"] for c in point["checks"]) else []),
            *(["**Oracle fixtures:** " + ("unchanged" if point["fixtures_unchanged"] else "CHANGED")] if fixture_globs(self.policy()) else []),
            "**Device access during checks:** " + ("allowed by policy" if self.policy().get("allow_device_access") else "blocked"),
            *(["**Physical radio:** " + ", ".join(spec.get("radio_checks", [])) + " passed on the radio, after every check, "
               "oracle check and independent QA passed; only the radio's port was open"] if spec.get("radio_checks") else []),
            "**Rounds:** " + str(verdict["round"]) + (" · safety paths implemented by opus" if self.read("approved-spec.json").get("safety") else ""),
            *(["**Always-affected paths (project policy):** " + ", ".join("`" + g + "`" for g in self.policy()["always_affected"])]
              if self.policy().get("always_affected") else []),
            *(["**Commit trailers:** " + "; ".join("`" + t + "`" for t in trailers)] if trailers else [])]
        carried = (context.get("pr_base") or {}).get("carried")
        if carried and base != carried["branch"]:
            lines += ["", "**Earlier work included:** " + str(carried["commits"]) + " commits of the unpublished branch `"
                      + carried["branch"] + "` (an earlier run that this run continued). The leak filter scanned every "
                      "commit since `" + base + "`, and the checks and QA above cover the whole candidate. The code "
                      "review does not read these commits."]
        parent = context.get("stack_parent") or {}
        target_branch = self.policy().get("target_branch", "main")
        if parent.get("status") == "STACKED" and base == parent.get("branch"):
            number = str(parent["number"])
            lines += ["", "Stacked on #" + number + ". Merge that PR first, with any merge method. Then this PR must go "
                      "to `" + target_branch + "`: GitHub changes its base when the branch of #" + number + " is deleted; "
                      "otherwise change the base by hand. After a squash or rebase merge this PR still lists the commits "
                      "of #" + number + ", and its diff holds only its own changes once `" + target_branch + "` is "
                      "merged into it. `rcf-refresh` (with `refresh_prs`) or `tools/rcf_refresh.py --apply` merges it once "
                      "the base of this PR is `" + target_branch + "`, and pushes nothing that conflicts or fails a "
                      "check. You can also merge it by hand."]
        until = ("its checks have passed" if self.policy().get("ci_checks", True)
                 else "it has no conflict with `" + target_branch + "`")
        if base != target_branch:
            until += " and its base `" + base + "` is merged"
        lines += ["", "This PR stays a draft until " + until + "."]
        issue = (self.state.get()[1].get("intake") or {}).get("issue")
        if isinstance(issue, int) and not isinstance(issue, bool) and issue > 0:
            lines += ["", "Fixes #" + str(issue)]  # the issue the run started from: the intake gate recorded it
        seed = context.get("seed")
        if seed:
            # Commit and file count only: the seed project's name may be on a deny list of this project.
            lines += ["", "**Seed source:** " + str(seed["files"]) + " files at commit `" + seed["commit"][:12]
                      + "` of a registered project, read-only (recorded in the run's seed.json)."]
        lines += ["", "radio-cps-factory run `" + self.order_id + "`. Commits are signed by the automation identity; "
                  "the signature is not an approval. Merging is the owner's decision."]
        return "\n".join(lines) + "\n"

    def review_summary(self) -> list[str]:
        """The PR body's lines about the code review. Each finding line passes the outbound leak filter on its own and
        is left out whole when it does not; publish scans the whole body again."""
        review = self.state.get()[1].get("review") or {}
        if not review.get("last"):
            return []
        records = [self.read(path) for path in review.get("records", [])]
        if not records:
            return ["**Code review:** none ran: the run has no change of its own to review."]
        refused = [x for r in records for x in r["refused"]]
        others = [f for r in records for f in r["findings"] if f["status"] in ("note", "disproved", "pre_existing")]
        notes = sum(f["status"] == "note" for f in others)
        shown, withheld, codes = [], 0, set()
        for finding in others:
            line = finding["status"] + ": " + review_line(finding)
            leaks = leakguard.scan_outbound({"note": line}, self.terms(), self.allow(), self.literals())
            if leaks:
                withheld += 1
                codes.update(code for leak in leaks for code in leak["reasons"])
            else:
                shown.append(line)
        more = len(shown) - REVIEW_PR_NOTES
        return ["**Code review:** " + str(len(records)) + (" review" if len(records) == 1 else " reviews")
                + ", the last at `" + records[-1]["commit"][:12] + "`: no blocking finding kept; "
                + str(len(others) - notes) + " demoted, " + str(notes) + " notes, "
                + str(len(refused)) + " findings refused by the gate, "
                + str(sum(x["severity"] == "blocking" for x in refused)) + " of them blocking.",
                *(["", "**Review notes:**", "", "```text", *shown[:REVIEW_PR_NOTES], "```"] if shown else []),
                *([str(more) + " more review notes are in the run's artifacts."] if more > 0 else []),
                *([str(withheld) + " review notes withheld by the outbound leak filter (" + ", ".join(sorted(codes))
                   + ")."] if withheld else []),
                *([""] if shown or withheld else [])]

    # -- stacking (ported from Factory v1)
    def stack_parent(self, policy: dict[str, Any], from_issue: bool = False) -> dict[str, Any]:
        """The open radio-cps-factory PR this run builds on. A run on the branch of an open PR continues that PR. A run
        from an issue is a separate request: it builds on the target branch and never stacks (issue #255)."""
        if policy.get("stack", True) is not True or policy.get("publication", "pull-request") != "pull-request":
            return {"status": "SKIPPED", "reason": "Stacking needs publication pull-request"}
        if git(self.cwd, "log", "--format=%H", "HEAD", "--not", "--remotes"):
            return {"status": "SKIPPED", "reason": "The run started from a branch with unpublished commits"}
        try:
            repo = gh_repo(self.cwd, policy.get("target_remote", "origin"))
        except ValueError as exc:
            return {"status": "SKIPPED", "reason": "Open PRs unavailable: " + str(exc)[:200]}
        listed = forge_execute(["gh", "pr", "list", "--state", "open", "--limit", "100", "--json",
                          "number,url,headRefName,baseRefName,createdAt,isCrossRepository,body", *repo], self.cwd)
        try:
            prs = json.loads(listed["stdout"]) if listed["exit_code"] == 0 else None
        except ValueError:
            prs = None
        if not isinstance(prs, list):
            return {"status": "SKIPPED", "reason": "Open PRs unavailable"}
        target = policy.get("target_branch", "main")
        current = git(self.cwd, "rev-parse", "--abbrev-ref", "HEAD")
        own = [p for p in prs if isinstance(p, dict) and not p.get("isCrossRepository") and p.get("headRefName") == current]
        if own:
            # A run on the branch of an open PR continues that PR, for example an adopted run that merges the target
            # into it (issue #131). It keeps its checkout and builds against that PR's base, never on another stack.
            base = str(own[0].get("baseRefName") or target)
            found = {"status": "CONTINUES", "number": own[0].get("number"), "url": own[0].get("url"), "branch": base}
            if base == target:
                return found
            remote = policy.get("target_remote", "origin")
            ref = "refs/remotes/" + remote + "/" + base
            self.fetch_branch(remote, base, ref, check=True)
            return found | {"ref": ref, "sha": git(self.cwd, "rev-parse", "--verify", ref + "^{commit}")}
        if from_issue:
            return {"status": "SKIPPED", "reason": "A run from an issue builds on the target branch"}
        ours = {p["headRefName"]: p for p in prs if isinstance(p, dict) and not p.get("isCrossRepository")
                and RUN_MARKER.search(str(p.get("body") or "")) and p.get("headRefName") and p["headRefName"] != current}
        bases = {p["baseRefName"] for p in ours.values()}
        def reaches(pr: dict[str, Any]) -> bool:
            seen = set()
            while pr["baseRefName"] != target:
                if pr["baseRefName"] not in ours or pr["baseRefName"] in seen:
                    return False
                seen.add(pr["baseRefName"])
                pr = ours[pr["baseRefName"]]
            return True
        tips = [p for name, p in ours.items() if name not in bases and reaches(p)]
        if not tips:
            return {"status": "NONE", "reason": "No open radio-cps-factory PR for " + target}
        if len(tips) > 1:
            # Independent stacks: the newest is not necessarily the one this order builds on. Stop before agents start.
            names = sorted(tips, key=lambda p: int(p.get("number", 0)))
            raise ValueError("Several open radio-cps-factory stacks for " + target + " end in "
                             + ", ".join("PR #" + str(p.get("number")) + " (" + p["headRefName"] + ")" for p in names)
                             + ". Run again with target_ref set to the branch this order builds on")
        tip = tips[0]
        remote = policy.get("target_remote", "origin")
        ref = "refs/remotes/" + remote + "/" + tip["headRefName"]
        self.fetch_branch(remote, tip["headRefName"], ref, check=True)
        head = git(self.cwd, "rev-parse", "--verify", ref + "^{commit}")
        git(self.cwd, "reset", "-q", "--keep", head)
        return {"status": "STACKED", "number": tip["number"], "url": tip.get("url"),
                "branch": tip["headRefName"], "ref": ref, "sha": head}

    def result(self, data: dict[str, Any]) -> dict[str, Any]:
        """The route after the rounds, from authoritative state, never from an agent."""
        _, state = self.state.get()
        self.fail_for_failed_node(state)
        verdict = state.get("verdict") or {}
        rounds = verdict.get("round", state.get("round", 0))
        ready = (bool(verdict.get("ready")) and not verdict.get("radio_pending") and verdict.get("commit") == self.head()
                 and not changed(self.cwd))
        failing = ", ".join(c["id"] for c in verdict.get("failing_checks", [])) or "none"
        if state.get("round", 0) > verdict.get("round", 0):
            # A node of the round failed before the verdict (an agent error, a provider usage limit, a gate error).
            # No gate judged this round, so the verdict of an earlier round would mislead.
            self.notice("escalated", "Escalated: round " + str(state["round"]) + " did not reach a verdict; nothing was "
                        "pushed", stage="escalation", status="node-failed")
            return {"ready": False, "status": "ESCALATED", "detail": (
                "Round " + str(state["round"]) + " did not reach a verdict: a node failed (" + str(state.get("stage"))
                + "), for example the agent provider's usage limit. The error is in the transcript: archon workflow logs "
                + self.order_id + ". Evidence: " + str(self.artifacts / "rounds")),
                    **metric_output("rcf-deliver", "ESCALATED", {"rcf.deliver_runs": 1, "rcf.deliver_escalated": 1})}
        # What the gate itself kept out of the candidate. With such a finding, "none" for checks or requirements
        # would mislead: QA did not run.
        kept_out = ([REJECTED + "; no check ran"] if verdict.get("commit_rejected") else []) \
            + (["Withheld by the leak filter: " + withheld_text(verdict["leaks"])] if verdict.get("leaks") else []) \
            + (["Reverted by the gate: " + ", ".join(verdict["reverted"][:10])] if verdict.get("reverted") else []) \
            + ([str(verdict["markers"])] if verdict.get("markers") else [])
        uncovered = ", ".join(verdict.get("uncovered", []))
        reason = str(verdict.get("reason", "the rounds did not finish"))
        refused = state.get("radio_refused") or {}
        if verdict.get("radio_pending") and refused.get("commit") == verdict.get("commit"):
            reason = reason.replace("; the radio session comes next", "") + "; the radio session was refused: " + str(refused.get("reason"))
        detail = ". ".join(
            ["Round " + str(rounds) + ": " + reason]
            + kept_out
            + (["Failing checks: " + failing] if failing != "none" or not kept_out else [])
            + (["Failing radio checks: " + ", ".join(c["id"] + " (log " + c["log"] + ")" for c in verdict["failing_radio"])]
               if verdict.get("failing_radio") else [])
            + (["Requirements not verified: " + (uncovered or "none")] if uncovered or not kept_out else [])
            + (["Review: " + report] if (report := ((state.get("review") or {}).get("last") or {}).get("report")) else [])
            + ["Evidence: " + str(self.artifacts / "rounds")])
        if not ready:
            self.notice("escalated", "Escalated: no ready candidate after round " + str(rounds)
                        + "; nothing was pushed", stage="escalation", status=str(state.get("stage") or "unknown").lower())
        status = "READY" if ready else "ESCALATED"
        return {"ready": ready, "status": status, "detail": detail,
                **metric_output("rcf-deliver", status, {"rcf.deliver_runs": 1, "rcf.deliver_escalated": int(not ready),
                                                        **({"rcf.deliver_rounds": rounds} if ready else {})})}

    # -- end of run
    def remove_seed(self) -> list[str]:
        """The seed is a copy of another project's files: seed.json stays as evidence, the files go."""
        if not (self.artifacts / SEED_DIR).exists():
            return []
        shutil.rmtree(self.artifacts / SEED_DIR)
        return [SEED_DIR]

    def remove_denials(self) -> list[str]:
        """The agents' settings go when no agent runs any more, and with them a `.claude` folder that holds nothing
        else. A resume writes them again (the denials node)."""
        removed = remove_agent_settings(self.cwd)
        if removed:
            self.clear_sandbox_leftovers()
            try:
                (self.cwd / ".claude").rmdir()  # only when nothing else is in it
            except OSError:
                pass
        return removed

    def finish(self, data: dict[str, Any]) -> dict[str, Any]:
        """Runs after success and failure (trigger_rule all_done): remove scratch so nothing is left behind."""
        removed = []
        if (self.cwd / QA_DIR).exists():
            shutil.rmtree(self.cwd / QA_DIR)
            removed.append(QA_DIR)
        removed += self.remove_seed()
        removed += self.remove_denials()
        try:
            _, state = self.state.get()
        except ValueError:
            state = {}
        # publish runs after finish: publication.json records the publication, not this file.
        result = {"stage": state.get("stage"), "removed": removed, "clean": not changed(self.cwd),
                  "failed_nodes": [str(n.get("node_id")) for n in failed_nodes()]}
        self.save("finish.json", result)
        self.fail_for_failed_node(state)
        return result

    def fail_for_failed_node(self, state: dict[str, Any]) -> None:
        """finish and result fail when a node of the run failed, so the run ends failed and names that node. An
        escalation is only for a round that finished with a verdict that is not ready. A resume then runs the failed
        node again, and finish and result after it. When only provider limits failed, Archon resumes the run itself
        when the limit resets."""
        failed = failed_nodes()
        if not failed:
            return
        if provider_limit_only(failed):
            raise ValueError("Round " + str(state.get("round", 0)) + " stopped at the agent provider's usage limit ("
                             + str(failed[0].get("node_id")) + "). Archon resumes this run when the limit resets. If it "
                             "does not, resume it: " + continue_command("resume", self.order_id))
        first = failed[0]
        # Archon resumes from completed nodes; a run whose first node failed has none and must start again.
        again = ("resume the run: " + continue_command("resume", self.order_id) if completed_nodes() else
                 "start the run again. Nothing completed, so it cannot be resumed")
        raise ValueError("Node " + str(first.get("node_id")) + " failed: " + str(first.get("error", "no error text"))[:400]
                         + ". Fix the cause, then " + again + ". Or end it: " + abandon_command(self.order_id))


def node_outcomes() -> list[dict[str, Any]]:
    """Archon's node outcomes of this invocation ($NODE_OUTCOMES_FILE); empty when there is none."""
    path = os.environ.get("NODE_OUTCOMES_FILE")
    try:
        nodes = json.loads(Path(path).read_text(encoding="utf-8"))["nodes"] if path else []
    except (OSError, ValueError, KeyError, TypeError):
        return []
    return [n for n in nodes if isinstance(n, dict)]


def completed_nodes() -> list[str]:
    return [str(n.get("node_id")) for n in node_outcomes() if n.get("state") == "completed"
            and n.get("node_id") not in ("finish", "result")]


def provider_limit_only(failed: list[dict[str, Any]]) -> bool:
    """True when every failed node stopped at the agent provider's usage limit, which Archon resumes itself."""
    return bool(failed) and all(any(text in str(n.get("error", "")) for text in PROVIDER_LIMIT_ERRORS) for n in failed)


def failed_nodes() -> list[dict[str, Any]]:
    """The failed top-level nodes of this run, from Archon's node outcomes of this invocation. finish and result
    themselves and the nodes inside a loop (their loop node fails with them) are left out."""
    return [n for n in node_outcomes() if n.get("state") == "failed"
            and n.get("node_id") not in ("finish", "result") and "." not in str(n.get("node_id", ""))]


def pack_root() -> Path:
    return Path(os.environ.get("PACK_DIR") or Path(__file__).resolve().parents[1])


def pack_digest() -> str:
    root = pack_root()
    digest = hashlib.sha256()
    files = []
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
        files += [Path(folder) / n for n in names if n != ".git"]
    for path in sorted(p for p in files if p.is_file()):
        digest.update(str(path.relative_to(root)).encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def project_policy(cwd: Path | None = None) -> dict[str, Any]:
    root = Path(git(cwd or Path.cwd(), "rev-parse", "--show-toplevel"))
    return validate_policy(load_policy(checkout_reader(root))[0])


def questions_of(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, str):
        value = json.loads(value or "{}")
    if isinstance(value, dict):
        value = value.get("questions", [])
    return value if isinstance(value, list) else []


ORACLE_REPO = re.compile(r"(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+|(?:https|ssh|file)://\S+?\.git|git@[^\s:]+:\S+?\.git)"
                         r"(?:@(?P<ref>[A-Za-z0-9._/-]+))?")


def parse_oracle_source(value: str) -> dict[str, str]:
    """An oracle source is a local directory, or a repository reference: owner/repo (GitHub, cloned with gh),
    or a git URL ending in .git (https, ssh, file, git@host:path.git); each optionally followed by @<branch, tag or commit>."""
    value = value.strip()
    if not value:
        raise ValueError("not set")
    path = Path(value).expanduser()
    if path.is_absolute() or value.startswith(("~", ".")):
        if not path.is_dir():
            raise ValueError("not a directory")
        return {"kind": "path", "path": str(path.resolve())}
    match = ORACLE_REPO.fullmatch(value)
    if not match or ".." in value:
        raise ValueError("neither a directory nor owner/repo[@ref] nor a git URL[@ref]")
    return {"kind": "repo", "repo": match.group("repo"), "ref": match.group("ref") or ""}


# The argument of an oracle check that the gate replaces with the command in the oracle's runner_env variable.
ORACLE_RUNNER = "{oracle_runner}"


def oracle_runner(entry: dict[str, Any]) -> list[str]:
    """The command in an oracle's runner_env variable: an argv as a JSON array of strings, or one command line split
    without a shell. An error names the variable, never its value."""
    name = str(entry["runner_env"])
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError("runner variable " + name + " is not set")
    try:
        argv = json.loads(value) if value.startswith("[") else shlex.split(value)
        safe_argv(argv)
    except ValueError:
        raise ValueError("runner variable " + name + " must hold a command without a shell: an argv as a JSON array "
                         "of strings, or one command line") from None
    if entry["source_env"] is None and any("{oracle}" in a for a in argv):
        raise ValueError("runner variable " + name + " uses {oracle}, but the oracle has no source_env")
    return argv


def mask_all(text: str, masks: dict[str, str]) -> str:
    """Replace each key of masks in text with its value in one pass, the longest key first."""
    keys = sorted((k for k in masks if k), key=len, reverse=True)
    return re.sub("|".join(map(re.escape, keys)), lambda m: masks[m.group(0)], text) if keys else text


@contextlib.contextmanager
def cleanup_on_signal(cleanup: Callable[[], Any]) -> Iterator[None]:
    """Archon's signal (cancel, abandon, node timeout) ends the gate without its finally blocks. Inside this block
    the gate runs cleanup first and then dies of the signal; execute() hands the signal on to it."""
    def end(number: int, frame: Any) -> None:
        cleanup()
        signal.signal(number, signal.SIG_DFL)
        os.kill(os.getpid(), number)
    signals = ARCHON_SIGNALS if threading.current_thread() is threading.main_thread() else ()
    previous = {number: signal.signal(number, end) for number in signals}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def remove_tree(path: Path) -> bool:
    """Remove a folder, also its folders that are read-only. True when it is gone."""
    for folder, names, _ in os.walk(path):
        for name in names:
            with contextlib.suppress(OSError):
                if not os.path.islink(os.path.join(folder, name)):
                    os.chmod(os.path.join(folder, name), 0o700)  # before os.walk lists it
    shutil.rmtree(path, ignore_errors=True)
    return not os.path.lexists(path)


def oracle_copy(source: Path, commit: str, target: Path) -> None:
    """Write a copy of an oracle checkout to target, a new folder outside every project and denied to the agents:
    the files that source tracks at the pinned commit, as committed, without .git. A local folder with no tracked
    files there (outside git, or ignored in an enclosing repository) is copied as it is, without .git; one in a
    repository whose commit git cannot read is not copied. The check may write in the copy; the oracle source and the
    clone stay as they are."""
    tree = ""
    if not commit and any((folder / ".git").exists() for folder in (source, *source.parents)):
        raise ValueError("git cannot read the oracle's repository")
    if commit:
        prefix = git(source, "rev-parse", "--show-prefix")
        tree = commit + ":" + prefix if prefix else commit
        if prefix and not git(source, "ls-tree", "--full-tree", commit, "--", prefix.rstrip("/")):
            tree = ""
    if not tree:
        shutil.copytree(source, target, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        return
    # A private index beside the copy: the source's own index and work tree are never written.
    target.mkdir()
    env = {"GIT_DIR": git(source, "rev-parse", "--absolute-git-dir"), "GIT_INDEX_FILE": str(target.parent / "index")}
    for argv in (["git", "read-tree", tree], ["git", "--work-tree=.", "checkout-index", "--all"]):
        if execute(argv, target, env=env)["exit_code"] != 0:
            raise ValueError("Copying the oracle failed")


class OracleRefused(ValueError):
    """An oracle repository App mode will not read; the text names the setting to change and nothing of the oracle."""


def oracle_refusal(check: dict[str, Any], reason: str) -> dict[str, Any]:
    """The record of an oracle check that could not run."""
    return {"id": check["id"], "oracle": check["oracle"], "argv": check["argv"], "isolated": True, "started_at": now(),
            "exit_code": None, "timed_out": False, "stdout": "", "stderr": reason}


def github_repo_of(repo: str) -> str | None:
    """owner/repo of an oracle repository reference that names GitHub (owner/repo or an https://github.com URL), else None."""
    match = re.fullmatch(r"(?:https://github\.com/)?([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?", repo)
    return match[1] if match and (repo.startswith("https://") or "://" not in repo) else None


def oracle_repos(policy: dict[str, Any]) -> set[str]:
    """The GitHub repositories that the oracle source variables name, casefolded: the only other repositories App
    mode takes a token for."""
    found: set[str] = set()
    for entry in oracles(policy):
        if entry["source_env"] is not None:
            with contextlib.suppress(ValueError):
                source = parse_oracle_source(os.environ.get(entry["source_env"], ""))
                if source["kind"] == "repo" and github_repo_of(source["repo"]):
                    found.add(str(github_repo_of(source["repo"])).casefold())
    return found


def app_jwt() -> str:
    """A 9-minute JWT of the App (RS256, iss = GITHUB_APP_ID), signed by openssl. An inline key goes through a pipe,
    never to disk or into an argument list."""
    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()
    issued = int(time.time())
    signing = b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()) + "." + b64(json.dumps(
        {"iat": issued - 60, "exp": issued + 540, "iss": os.environ[APP_ID_ENV].strip()}).encode())
    path = os.environ.get("GITHUB_APP_PRIVATE_KEY_PATH", "").strip()
    inline = os.environ.get("GITHUB_APP_PRIVATE_KEY", "").replace("\\n", "\n")
    read = write = -1
    try:
        if path:
            key = str(Path(path).expanduser())
            fds: tuple[int, ...] = ()
        else:
            read, write = os.pipe()
            os.write(write, inline.encode())
            os.close(write)
            write = -1
            key, fds = "/dev/fd/" + str(read), (read,)
        signed = subprocess.run(["openssl", "dgst", "-sha256", "-sign", key], input=signing.encode(), capture_output=True,
                                timeout=30, pass_fds=fds)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Signing the App's JWT failed: " + str(exc)[:200]) from None
    finally:
        for fd in (read, write):
            if fd >= 0:
                os.close(fd)
    if signed.returncode != 0 or not signed.stdout:
        raise ValueError("Signing the App's JWT failed; check GITHUB_APP_PRIVATE_KEY(_PATH)")
    return signing + "." + b64(signed.stdout)


def github_api(method: str, path: str, bearer: str, body: dict[str, Any] | None = None) -> Any:
    """One call to api.github.com. An error names the method, path and status, never the answer."""
    request = urllib.request.Request("https://api.github.com" + path, method=method, headers={
        "Authorization": "Bearer " + bearer, "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
        data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(request, timeout=30) as answer:
            return json.loads(answer.read().decode())
    except urllib.error.HTTPError as exc:
        raise ValueError("GitHub " + method + " " + path + " answered " + str(exc.code)) from None
    except (OSError, ValueError) as exc:
        raise ValueError("GitHub " + method + " " + path + " failed: " + type(exc).__name__) from None


def repo_token(repo: str, permissions: dict[str, str]) -> str:
    """A token for exactly one repository with exactly these permissions: minted with the App's key, never taken from
    Archon's credential source, which hands out the installation's whole access. A grant that is wider than asked is
    refused (GitHub adds metadata: read to every installation token; that one is expected)."""
    jwt = app_jwt()
    try:
        installation = github_api("GET", "/repos/" + repo + "/installation", jwt)
    except ValueError as exc:
        if "answered 404" in str(exc):
            raise ValueError("The GitHub App is not installed on " + repo) from None
        raise
    granted = github_api("POST", "/app/installations/" + str(installation["id"]) + "/access_tokens", jwt,
                         {"repositories": [repo.split("/")[1]], "permissions": permissions})
    token = granted.get("token") if isinstance(granted, dict) else None
    if isinstance(token, str) and token:
        APP_TOKENS.add(token)
    names = [r.get("full_name", "").casefold() for r in granted.get("repositories") or [] if isinstance(r, dict)]
    given = granted.get("permissions") if isinstance(granted.get("permissions"), dict) else {}
    given = {k: v for k, v in given.items() if (k, v) != ("metadata", "read")}
    if not token or names != [repo.casefold()] or given != permissions:
        raise ValueError("GitHub did not grant exactly " + ", ".join(f"{k}: {v}" for k, v in sorted(permissions.items()))
                         + " for exactly " + repo)
    return token


def repo_read_token(repo: str) -> str:
    """A read-only token for exactly one repository (an oracle clone's)."""
    return repo_token(repo, {"contents": "read"})


def use_tool_app_token(cwd: Path, remote: str, permissions: dict[str, str]) -> None:
    """For a tool that runs outside a run (tools/rcf_ready.py, tools/rcf_refresh.py): in App mode, mint a token for
    the checkout's repository with these permissions, and use it for every gh, git and archon forge call the tool
    makes. Archon serves tokens only to its own runs. In every other mode this does nothing. The token stays out of
    os.environ, so no command the tool runs inherits it. Raises ValueError, before any forge call, when no token
    can be minted. The settings come from the environment and ~/.archon/.env (load_tool_settings)."""
    load_tool_settings()
    if forge_mode() != "app":
        return
    problem = forge_remote_problem(cwd, remote)[1]
    if problem:
        raise ValueError(problem)
    got = execute(["git", "remote", "get-url", "--push", remote], cwd)
    repo = github_repo_of(got["stdout"].strip()) if got["exit_code"] == 0 else None
    if not repo:
        raise ValueError("The remote " + remote + " is not a GitHub repository")
    TOOL_APP.update({"repo": repo, "permissions": permissions, "token": repo_token(repo, permissions),
                     "minted": time.monotonic()})


def tool_token() -> str:
    """The tool's token, minted again through repo_token once it is older than TOOL_TOKEN_LIFE."""
    if time.monotonic() - TOOL_APP["minted"] > TOOL_TOKEN_LIFE:
        TOOL_APP.update({"token": repo_token(TOOL_APP["repo"], TOOL_APP["permissions"]), "minted": time.monotonic()})
    return TOOL_APP["token"]


def tool_forge_env() -> dict[str, str] | None:
    """The environment of an `archon forge` call. Outside a run, Archon's forge takes GH_TOKEN from the call; the
    run-identity flag keeps it over a GH_TOKEN in ~/.archon/.env (spike of issue #334)."""
    if not TOOL_APP:
        return None
    return {"GH_TOKEN": tool_token(), "GITHUB_TOKEN": "", "ARCHON_RUN_GITHUB_IDENTITY": "1"}


def oracle_checkout(source: dict[str, str], cache: Path | None = None, allowed: set[str] | None = None) -> tuple[Path, str]:
    """A private clone per oracle repository under the Archon home, outside every project. Updated in place,
    checked out detached at the reference; never a worktree of a project repository. In App mode a GitHub repository
    is fetched with a read-only token for that one repository, and only when a source variable of the policy names it
    (allowed, casefolded)."""
    if source["kind"] == "path":
        path = Path(source["path"])
        commit = execute(["git", "rev-parse", "HEAD"], path)
        return path, commit["stdout"].strip() if commit["exit_code"] == 0 else ""
    repo = source["repo"]
    url = repo if "://" in repo or repo.startswith("git@") else "https://github.com/" + repo + ".git"
    home = archon_home()
    ref = source["ref"]
    # One clone per repository and reference: runs on other references never change this checkout.
    key = hashlib.sha256((url + "\0" + ref).encode()).hexdigest()[:16]
    target = (cache or home / "radio-cps-factory" / "oracles") / key
    target.parent.mkdir(parents=True, exist_ok=True)
    named = None
    if forge_mode() == "app":
        named = github_repo_of(repo)
        if not named:
            raise OracleRefused("In App mode an oracle repository must be a GitHub owner/repo or an https://github.com "
                                "URL; change the oracle's source_env variable in ~/.archon/.env")
        if named.casefold() not in (allowed or set()):
            raise OracleRefused("The oracle repository is not named by any oracle source variable of the project "
                                "policy; set it as the value of an oracle's source_env variable in ~/.archon/.env")
    # Runs on the same reference take turns while the clone is cloned, fetched and checked out.
    with open(target.with_name(target.name + ".lock"), "w") as lock:
        if not wait_for_flock(lock, ORACLE_CLONE_WAIT, 1):
            raise ValueError("Another run is updating the oracle clone; try again later")
        return _update_oracle_clone(url, repo, ref, target, repo_read_token(named) if named else None, named)


def _update_oracle_clone(url: str, repo: str, ref: str, target: Path, token: str | None = None,
                         named: str | None = None) -> tuple[Path, str]:
    """Clone or update the oracle clone. With a token (App mode) git alone talks to the repository, with only that
    token; otherwise gh clones owner/repo as before."""
    cut = Secrets(frozenset(SECRET_ENVS))
    network: dict[str, Any] = {} if token is None else {
        "env": {"RCF_FORGE_TOKEN": token, "GIT_SSH_COMMAND": "false"}, "secrets": cut}
    prefix = [] if token is None else forge_git_prefix()
    if not (target / ".git").is_dir():
        partial = target.with_name(target.name + ".partial")
        shutil.rmtree(partial, ignore_errors=True)
        clone = execute(["gh", "repo", "clone", repo, str(partial), "--", "--quiet", "--no-checkout"]
                        if token is None and url.startswith("https://github.com/") and "://" not in repo else
                        ["git", *prefix, "clone", "--quiet", "--no-checkout", url, str(partial)], target.parent,
                        timeout=ORACLE_CLONE_SECONDS, **network)
        if clone["exit_code"] != 0:
            raise ValueError("Cloning the oracle repository failed: " + clone["stderr"][:300])
        partial.rename(target)
    elif named:
        git(target, "remote", "set-url", "origin", "https://github.com/" + named + ".git")
    fetched = execute(["git", *prefix, "fetch", "--quiet", "--tags", "origin"], target, timeout=ORACLE_FETCH_SECONDS, **network)
    if fetched["exit_code"] != 0:
        raise ValueError("Fetching the oracle repository failed: " + fetched["stderr"][:300])
    if not ref:
        head = execute(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], target)
        ref = head["stdout"].strip() or "origin/main"
    elif execute(["git", "rev-parse", "--verify", "--quiet", "origin/" + ref], target)["exit_code"] == 0:
        ref = "origin/" + ref
    git(target, "checkout", "--quiet", "--force", "--detach", ref)
    git(target, "clean", "-qfdx")
    return target, git(target, "rev-parse", "HEAD")


def desk_entry(group: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    if isinstance(group, str):
        group = json.loads(group or "{}")
    if not isinstance(group, dict):
        raise ValueError("The oracle desk needs one group: {oracle, questions, fixture_ids}")
    policy = project_policy()
    entry = next((e for e in oracles(policy) if e["id"] == group.get("oracle") and e["source_env"] is not None), None)
    if entry is None:
        raise ValueError("The project policy has no oracle desk named " + str(group.get("oracle")))
    return entry, group


def oracle_locate(data: dict[str, Any]) -> dict[str, Any]:
    """Child workflow only: one oracle's local checkout. Its path and commit stay in the child's local run record."""
    entry, group = desk_entry(data.get("group"))
    path, commit = oracle_checkout(parse_oracle_source(os.environ.get(str(entry["source_env"]), "")),
                                   allowed=oracle_repos(project_policy()))
    return {"oracle": entry["id"], "path": str(path), "commit": commit,
            "questions": questions_of(group.get("questions")), "fixture_ids": group.get("fixture_ids", [])}


def oracle_filter(data: dict[str, Any]) -> dict[str, Any]:
    """Child workflow: filter the oracle agent's answers. Its output is the only thing the parent receives."""
    located = data.get("located") if isinstance(data.get("located"), dict) else {}
    answers = (data.get("report") or {}).get("answers", [])
    terms = leakguard.deny_terms(deny_envs(project_policy()))
    result = leakguard.filter_answers(located.get("questions", []), answers, terms, set(located.get("fixture_ids") or []))
    return {**result, "oracle": located.get("oracle")}


NOT_FAILED = "not_failed"
PROVIDER_LIMIT = "provider_limit"


def unexcused(failing: list[dict[str, Any]], allowed: set[str]) -> list[dict[str, Any]]:
    """The failing check records that stop the baseline: only a check that ran and failed is excused by the issue's
    `Baseline failing:` line; one that gave no result still blocks."""
    return [c for c in failing if c["exit_code"] != 0
            and not (c["id"] in allowed and (c["exit_code"] is not None or c["timed_out"]))]


def request_failed() -> bool:
    return any(n.get("node_id") == "request" and n.get("state") == "failed" for n in node_outcomes())


def failed_issue(data: dict[str, Any], gates: Gates | None) -> int | None:
    """The issue to comment on: for rcf-deliver the one `request` recorded; a deliver run whose `request` failed
    recorded none and names none. rcf-bench and rcf-analyze pass no gates: their `request` takes exactly the input
    `issue`, so it is the issue whether `request` failed, completed or never ran. An input that is no positive whole
    number names none."""
    try:
        recorded = (gates.state.get()[1].get("intake") or {}).get("issue") if gates else None
    except ValueError:  # a run that failed at preflight may have no state document yet
        recorded = None
    if recorded:
        return recorded
    if gates and request_failed():
        return None
    try:
        return intake.issue_number(data.get("issue"))
    except ValueError:
        return None


def policy_scan(gates: Gates | None, cwd: Path) -> tuple[list[str], list[str], list[str]] | None:
    """The outbound leak filter's deny terms, allow list and literals; None when the run has no policy yet, so the
    comment holds fixed words only. rcf-deliver reads them from its run context; a context it cannot read counts as no
    policy. The other workflows read the project's policy file, which has the same keys: an absent file is no policy,
    one that is present and invalid (validate_policy) raises ValueError, which the caller also counts as no policy."""
    if gates:
        try:
            return gates.terms(), gates.allow(), gates.literals()
        except (ValueError, KeyError, TypeError):
            return None
    try:
        raw, _ = load_policy(checkout_reader(cwd))
    except PolicyRefused as exc:
        if exc.code == "policy_missing":
            return None
        raise
    policy = validate_policy(raw)
    return (leakguard.deny_terms(deny_envs(policy)), list(policy.get("leak_allow") or []),
            list(policy.get("leak_allow_literals") or []))


def issue_failed(data: dict[str, Any], execute: Callable[..., dict[str, Any]] | None = None,
                 gates: Gates | None = None) -> dict[str, Any]:
    """Comment on the issue that the run ended failed (all three workflows: data["workflow"], default deliver). It runs
    after result also when result failed, and reads no node output, because Archon never passes a failed node's output
    on: it reads Archon's node outcomes, the run's input `issue`, and for rcf-deliver the run state and the baseline
    record. A normal end (issue-end posts it) and a stop at a provider usage limit (Archon resumes the run)
    post nothing. The text is fixed words and allow-listed ids, scanned by the outbound leak filter; ids that it finds
    something in are withheld whole; a run with no readable policy posts fixed words without a scan. It never raises (docs/intake.md)."""
    if not any(n.get("node_id") == "result" and n.get("state") == "failed" for n in node_outcomes()):
        return {"posted": False, "reason": NOT_FAILED}
    failed = failed_nodes()
    if provider_limit_only(failed):
        return {"posted": False, "reason": PROVIDER_LIMIT}
    workflow = str(data.get("workflow") or "deliver")
    try:
        if workflow == "deliver":
            gates = gates or Gates()
            cwd, run_id = gates.cwd, gates.order_id
        else:
            gates, run_id = None, os.environ.get("WORKFLOW_ID", "")
            cwd = Path(git(Path.cwd(), "rev-parse", "--show-toplevel"))
        number = failed_issue(data, gates)
        if not number:
            return {"posted": False, "reason": intake.NOT_FROM_ISSUE}
        node = str(failed[0]["node_id"]) if failed else "result"
        checks, commit = gates.baseline_blocked() if gates and node == "baseline" else ([], "")
        advice = "baseline" if checks else "resume" if completed_nodes() else "restart"

        postable = len(checks) <= intake.CHECKS_LIMIT and all(intake.CHECK_ID.fullmatch(c) for c in checks)

        def text(omitted: str) -> str:
            leaked = omitted == "withheld"
            return intake.failed_text(workflow, run_id, node, advice, () if omitted else tuple(checks),
                                      "" if leaked else commit, omitted if checks else "")

        try:
            scan = policy_scan(gates, cwd)
        except ValueError:  # a policy that cannot be read is the same as none: the comment is fixed words only
            scan = None

        def clean(body: str) -> bool:
            return scan is not None and not leakguard.scan_outbound({"comment": body}, *scan)
        body = text("" if postable else "unlisted")
        if postable and checks and not clean(body):
            body = text("withheld")
        if scan is not None and not clean(body):
            return {"posted": False, "reason": intake.COMMENT_WITHHELD}
        return intake.post(int(number), body, cwd, execute)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        return {"posted": False, "reason": intake.COMMENT_FAILED}


ACTIONS = ("preflight", "init", "denials", "baseline", "request", "oracle_questions", "oracle_answers", "spec", "approve", "spec_result", "round_start",
           "co_changes", "run_check", "handoff", "checkpoint", "qa_prepare", "qa_check", "qa",
           "review_start", "review_findings", "review_gate", "radio_plan", "radio", "verdict", "result", "publish", "ci", "finish")


def gate_action(method: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """One gate action is one process. Values the action keeps (Gates.cached, Gates.fetch_branch) start empty when the
    action is called from outside (main, or a test), live while it runs, actions it calls included, and end with it."""
    @functools.wraps(method)
    def run(self: Gates, *args: Any, **kwargs: Any) -> dict[str, Any]:
        if self._depth == 0:
            self._cache.clear()
        self._depth += 1
        try:
            return method(self, *args, **kwargs)
        finally:
            self._depth -= 1
            if self._depth == 0:
                self._cache.clear()
    return run


for _action in ACTIONS:
    setattr(Gates, _action, gate_action(getattr(Gates, _action)))


def main() -> int:
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    data = json.loads(os.environ.get("INPUTS_DATA") or "{}")
    try:
        if action == "oracle_filter":
            result = oracle_filter(data)
        elif action == "oracle_locate":
            result = oracle_locate(data)
        elif action == "issue_comment":
            result = intake.run_comment(data)  # all three workflows; never fails the run (docs/intake.md)
        elif action == "issue_failed":
            result = issue_failed(data)  # all three workflows; never fails the run (docs/intake.md)
        elif action == "item_title":
            result = intake.run_item_title(data)  # rcf-item-title; never fails the run (docs/profiles.md)
        elif action.startswith("bench_"):
            import bench_gates  # the rcf-bench workflow (docs/bench.md); loaded only for its actions
            result = bench_gates.run_action(action, data)
        elif action.startswith("triage_"):
            import triage  # the rcf-triage workflow (docs/intake.md); loaded only for its actions
            result = triage.run_action(action, data)
        elif action.startswith("refresh_"):
            import refresh  # the rcf-refresh workflow (docs/architecture.md); loaded only for its actions
            result = refresh.run_action(action, data)
        elif action.startswith("land_queue_"):
            import land_queue  # the rcf-land-queue workflow (docs/profiles.md); loaded only for its action
            result = land_queue.run_action(action, data)
        elif action.startswith("analyze_"):
            import analyze_gates  # the rcf-analyze workflow (docs/analyze.md); loaded only for its actions
            result = analyze_gates.run_action(action, data)
        elif action in ACTIONS:
            result = getattr(Gates(), action)(data)
        else:
            raise ValueError("Unknown action: " + action)
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
