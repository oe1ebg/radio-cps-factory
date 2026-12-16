"""Gate actions of the rcf-bench workflow: one batch of bench work in an oracle repository (docs/bench.md).

rcf.py's main() hands every action that starts with "bench_" to BenchGates. The rules of the plan, the job files and
the outputs are in bench.py; every remote step goes through remote.py. The run state is the native Archon state
document rcf/bench/<run id>; evidence (the plan, command logs, the job's files and outputs, the analysis) is in the
run's artifacts. Nothing of a bench run leaves the machine, with two exceptions, both approved with the batch. The input
files go to the bench host and the VM: finish removes the job folder on the bench host, the VM agent removes its own
copies, which no gate can check. For a batch that uses {checkout}, the repository at the run's start commit, with its
history, goes to the project's clone on the bench host, which stays there. Node outputs and notices carry states,
counts, step numbers and command ids, never the output of a bench command or a file of the job.
"""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ask  # noqa: E402
import bench  # noqa: E402
import intake  # noqa: E402
import rcf  # noqa: E402
import remote  # noqa: E402

STATE_PREFIX = "rcf/bench/"
PLAN_ROUNDS = 4  # the first plan and at most 3 reworks; max_iterations of the planning loop in rcf-bench.yaml
VM_WAIT_ITERATIONS = 10000  # max_iterations of the vm-wait loop in rcf-bench.yaml
QUEUE_ITERATIONS = 10000  # max_iterations of the queue loop in rcf-bench.yaml
# Timeouts of the gate nodes that run bench commands (rcf-bench.yaml, in seconds). plan-check refuses a plan whose
# commands could outlast them: the lock wait and the commands, plus the copy of the outputs and the gate margin.
# vm-start: agent_start_seconds at most (3600), plus the last calls and the gate margin.
NODE_TIMEOUT_SECONDS = {"vm-start": 4200, "dispatch": 21600, "collect": 21600, "finish": 21600}
FETCH_SECONDS = 3600
FETCH_MAX_BYTES = 2 * 1024 ** 3
STATUS_LIMITS = {"CLAIMED": 4096, "RESULTS.md": 1024 * 1024, "FAILED": 64 * 1024, "CANCELLED": 4096}
JOB_FILES = ["CLAIMED", "FAILED", "RESULT.json", "RESULTS.md", "out"]
APPROVE_NODE = "approve"
LOCK_PURPOSE = "batch"
WAITING_STATES = ("waiting", "claimed", "unreachable")
PROBE_SECONDS = 30
GUEST_CALL_SECONDS = 60  # one virsh call to the QEMU guest agent, over SSH
GUEST_PAUSE_SECONDS = 5  # between two tries while the guest boots or the task starts
EXEC_PAUSE_SECONDS = 1  # between two reads of one guest command's status
POWERSHELL = "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
TASK_WORD = re.compile(r"[A-Za-z]{1,30}")  # an enum name of the task, as PowerShell prints it
LIBVIRT_URI = re.compile(r"[a-z+]+:///[A-Za-z0-9/_.-]*")  # the value of the bench libvirt_uri_env variable
PROBLEMS_MAX = 50
# The status words of bench_result: the allow-list of the ended comment on the issue (intake.end_fields).
END_STATUSES = ("DONE", "STOPPED", "REJECTED", "INCOMPLETE", "FAILED", "EXPIRED", "UNANALYSED")
# What the agents of a bench run must not read, beyond the delivery denials (rcf.agent_denials): the SSH keys and
# configuration that reach the bench host.
EXTRA_DENIALS = ("~/.ssh",)
ACTIONS = ("bench_preflight", "bench_denials", "bench_request", "bench_plan_start", "bench_plan_check", "bench_plan_result",
           "bench_vm_start", "bench_queue_check", "bench_dispatch", "bench_vm_check", "bench_collect", "bench_finish", "bench_result")


def iso(moment: datetime) -> str:
    return bench.iso(moment)


def parse_time(text: Any) -> datetime:
    if not isinstance(text, str):
        raise ValueError("A time in the run state is missing")
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def as_object(value: Any) -> Any:
    """A with: value: Archon passes an object, or JSON text of one."""
    if isinstance(value, str):
        try:
            return json.loads(value) if value.strip() else None
        except ValueError:
            return None
    return value


def is_live(run_id: str) -> bool:
    """Whether the run that holds the bench lock is still live on this Archon install (rcf.run_is_live). Without that
    check, every holder counts as live: a lock is never broken on doubt."""
    check = getattr(rcf, "run_is_live", None)
    if check is None:
        return True
    try:
        return bool(check(run_id))
    except Exception:  # noqa: BLE001 - fail closed: an unknown answer keeps the lock
        return True


def numbered(plan: dict[str, Any], kind: str, phase: str | None = None) -> list[tuple[int, dict[str, Any]]]:
    """(step number from 1, step) of the plan's steps of one kind, and of one phase for command steps."""
    return [(i + 1, s) for i, s in enumerate(plan["steps"])
            if s.get("kind") == kind and (phase is None or s.get("phase") == phase)]


def plan_uses(plan: dict[str, Any], policy: dict[str, Any], name: str) -> bool:
    """Whether a command step of the plan, before or after, uses the reserved placeholder {name} (bench.RESERVED)."""
    commands = {c["id"]: c for c in policy.get("commands", [])}
    return any(bench.uses(commands[s["id"]], name) for _, s in numbered(plan, "command") if s.get("id") in commands)


def needs_job_folder(plan: dict[str, Any], policy: dict[str, Any]) -> bool:
    """A job folder on the bench host: for a VM step, and for a batch whose commands use {job}."""
    return bool(numbered(plan, "vm")) or plan_uses(plan, policy, "job")


def timing_problems(plan: dict[str, Any], policy: dict[str, Any]) -> list[str]:
    """The bench commands of a plan must finish within the gate nodes that run them (NODE_TIMEOUT_SECONDS)."""
    commands = {c["id"]: c for c in policy.get("commands", [])}

    def total(phase: str) -> int:
        return sum(commands[s["id"]].get("timeout_seconds", 300) for _, s in numbered(plan, "command", phase)
                   if s.get("id") in commands)
    problems = []
    copies = 2 * bench.INPUT_COPY_SECONDS * len(bench.inputs_of(plan))
    sync = rcf.SYNC_SECONDS if plan_uses(plan, policy, "checkout") else 0
    before = bench.setting(policy, "lock_wait_seconds") + sync + total("before") + copies + rcf.GATE_MARGIN_SECONDS
    if before > NODE_TIMEOUT_SECONDS["dispatch"]:
        problems.append("The lock wait, " + ("the update of the bench checkout, " if sync else "")
                        + "the before steps and the copies of the inputs may take " + str(before) + " seconds; dispatch allows "
                        + str(NODE_TIMEOUT_SECONDS["dispatch"]) + ". Use fewer or shorter steps")
    after = total("after") + FETCH_SECONDS + rcf.GATE_MARGIN_SECONDS
    if after > min(NODE_TIMEOUT_SECONDS["collect"], NODE_TIMEOUT_SECONDS["finish"]):
        problems.append("The after steps and the copy of the outputs may take " + str(after) + " seconds; collect allows "
                        + str(NODE_TIMEOUT_SECONDS["collect"]) + ". Use fewer or shorter steps")
    return problems


def batch_text(run_id: str, plan: dict[str, Any], policy: dict[str, Any], digest: str,
               inputs: list[dict[str, Any]] | None = None, commit: str = "", closing: str = "") -> str:
    """The whole batch in plain text, for the owner's approval: every bench command with the argv that runs, every
    VM step with its program, inputs and outputs, and the content of every input file by its hash. closing: a
    sentence after the summary (rcf-analyze: the observations the batch is meant to close)."""
    commands = {c["id"]: c for c in policy["commands"]}
    lines = ["Bench batch of run " + run_id + ". Approve to run it exactly as written; reject to stop the run. The "
             "approval covers this batch only (digest " + digest[:16] + ").", ""]
    if plan.get("summary", "").strip():
        lines += [plan["summary"].strip(), ""]
    if closing.strip():
        lines += [closing.strip(), ""]
    lines += ["Steps:", ""]
    for n, step in enumerate(plan["steps"], 1):
        if step["kind"] == "command":
            where = "bench host, before the VM job" if step["phase"] == "before" else "bench host, after the VM job"
            argv = bench.expand(commands[step["id"]], step.get("params", {}))
            lines += [str(n) + ". " + where + ": " + step["id"], "   argv: " + shlex.join(argv)]
            if bench.uses(commands[step["id"]], "job"):
                lines += ["   {job} is this run's job folder on the bench host."]
            if bench.uses(commands[step["id"]], "checkout"):
                lines += ["   {checkout} is this project's clone on the bench host."]
        else:
            agent = bench.plan_agent(plan, policy)
            program = ("none (no vendor program)" if step["program"] == bench.PROGRAM_NONE else
                       step["program"] + ", version " + step["version"] + ", radio model " + step["model"])
            optional = step.get("optional", [])
            outputs = [name + (" (optional)" if name in optional else "") for name in step.get("outputs", [])]
            lines += [str(n) + ". VM agent" + (" " + agent if agent else "") + ": " + step["text"].strip(),
                      "   Program: " + program, "   Outputs: " + (", ".join(outputs) or "none")]
            if step.get("inputs"):
                lines.append("   Inputs: " + ", ".join(bench.input_name(p) + " (from " + p + ")" for p in step["inputs"]))
    if plan_uses(plan, policy, "checkout"):
        lines += ["", "Checkout. Approval sends this repository at commit " + commit + ", with its history, to the bench "
                  "host. Before step 1 the run brings {checkout} to exactly this commit and removes everything else in it. "
                  "The clone stays on the bench host after the run."]
    if inputs:
        lines += ["", "Input files. Approval sends exactly this content to the bench host and the VM. The run removes the "
                  "job folder on the bench host; the VM agent removes its own copies, which the run cannot check:"]
        for item in inputs:
            root = "data folder" if item["root"] == "data" else "repository at " + commit[:12]
            lines.append("- " + item["path"] + ": " + root + ", " + str(item["bytes"]) + " bytes, sha256 " + item["sha256"])
    wait = bench.setting(policy, "wait_seconds")
    if numbered(plan, "vm"):
        lines += ["", "The VM job may take up to " + str(wait) + " seconds; the run checks it every "
                  + str(bench.setting(policy, "poll_seconds")) + " seconds."]
    else:
        lines += ["", "No VM step: the bench host runs the commands; nothing goes to the VM agent."]
    return "\n".join(lines)


def denial_settings(cwd: Path) -> dict[str, Any]:
    """The checkout's .claude/settings.json for the bench agents: the delivery denials (no policy: the pinned oracle
    clones, the signing files, Archon's environment files) and the SSH folder. A path a rule cannot hold fails closed."""
    settings = rcf.agent_settings({}, cwd)
    rules = settings["permissions"]["deny"]
    for path in EXTRA_DENIALS:
        expanded = str(Path(path).expanduser())
        for name in dict.fromkeys((os.path.abspath(expanded), os.path.realpath(expanded))):
            if not rcf.RULE_PATH.fullmatch(name):
                raise ValueError("A path the agents must not read cannot be written as a permission rule: " + name)
            rules += ["Read(/" + name + ")", "Read(/" + name + "/**)"]
    settings["permissions"]["deny"] = list(dict.fromkeys(rules))
    return settings


def write_denials(cwd: Path) -> list[str]:
    """Write the bench agents' settings (denial_settings) through rcf.write_agent_settings, which also places the
    pack's skill and proves that git sees none of it."""
    return rcf.write_agent_settings({}, cwd, denial_settings(cwd))


def remove_denials(cwd: Path) -> list[str]:
    removed = rcf.remove_agent_settings(cwd)
    if removed:
        try:
            (cwd / ".claude").rmdir()  # only when nothing else is in it
        except OSError:
            pass
    return removed


class GuestError(ValueError):
    """A call to the QEMU guest agent did not give a usable answer. The text names the kind of failure only."""


def task_script(name: str, start: bool = False) -> str:
    """The PowerShell text that reads (or starts) the agent's scheduled task. The policy pattern keeps a quote out of
    the name; it is asserted again here because the name goes inside single quotes. Enum names, never schtasks text:
    the answer does not depend on the guest's language."""
    if not bench.AGENT_TASK.fullmatch(name):
        raise ValueError("The agent task name is not valid")
    if start:
        return "$ErrorActionPreference = 'Stop'; Start-ScheduledTask -TaskName '" + name + "'"
    # No double quote anywhere: the guest agent quotes each argument, and PowerShell reads the quotes again.
    return ("$ErrorActionPreference = 'Stop'; $t = @(Get-ScheduledTask | Where-Object { $_.TaskName -eq '" + name + "' }); "
            "$o = [ordered]@{found = ($t.Count -gt 0)}; if ($t.Count -gt 0) { $o.State = $t[0].State.ToString(); "
            "$o.RunLevel = $t[0].Principal.RunLevel.ToString(); $o.LogonType = $t[0].Principal.LogonType.ToString(); "
            # Highest privileges elevate only a member of the local Administrators group (well-known SID, any language).
            "$u = $t[0].Principal.UserId; $sid = if ($u -match '^S-1-') { $u } else { ([System.Security.Principal.NTAccount]$u)"
            ".Translate([System.Security.Principal.SecurityIdentifier]).Value }; "
            "$o.Admin = (@(Get-LocalGroupMember -SID 'S-1-5-32-544' | Where-Object { $_.SID.Value -eq $sid }).Count -gt 0) }; "
            "[pscustomobject]$o | ConvertTo-Json -Compress")


def fingerprint_script(folder: str, sha: str) -> str:
    """The PowerShell text that tells whether the VM holds the fingerprint of an applied tools file. Read-only. The
    folder and the name are checked here again because they go inside single quotes; no double quote anywhere."""
    path = bench.vm_tools_dir(folder) + "\\" + bench.fingerprint_name(sha)
    return ("$ErrorActionPreference = 'Stop'; if (Test-Path -LiteralPath '" + path + "' -PathType Leaf) "
            "{ 'present' } else { 'absent' }")


def kept_text(job_ids: list[str | None]) -> str:
    """The end of an error after the copy of a job folder failed: which folder stays, and for how long. An empty job ID
    is no kept folder."""
    return "".join(". Job folder " + job_id + " on the bench host was kept: its files were not copied into the run's "
                   "artifacts. A resume tries the copy again. The next gate that takes the bench can remove the folder, "
                   "so resume or copy the files by hand before that" for job_id in job_ids if job_id)


def sign_job(key: Path, message: bytes) -> bytes:
    """The SSH signature (JOB.sig) of message with the job key. ssh-keygen asks before it overwrites a signature file,
    so it signs in a fresh folder; no prompt can open (no terminal, no askpass), so an encrypted key fails at once. The
    error never names the key's path."""
    with tempfile.TemporaryDirectory(prefix="rcf-job-") as tmp:
        path = Path(tmp) / "message"
        path.write_bytes(message)
        try:
            signed = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", bench.JOB_NAMESPACE, str(path)],
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=30, start_new_session=True,
                                    env={**os.environ, "SSH_ASKPASS_REQUIRE": "never"}).returncode
        except subprocess.TimeoutExpired:
            signed = None
        signature = Path(str(path) + ".sig")
        if signed != 0 or not signature.is_file():
            raise ValueError(bench.JOB_KEY_ENV + ": the job signing key cannot sign; it must be an unencrypted SSH private key")
        return signature.read_bytes()


class BenchGates:
    def __init__(self, cwd: Path | None = None, artifacts: Path | None = None, run_id: str | None = None,
                 state: Any = None, archon: list[str] | None = None, clock: Callable[[], datetime] | None = None,
                 environ: dict[str, str] | None = None, live: Callable[[str], bool] | None = None,
                 approve_node: str = APPROVE_NODE, job_number: int = 1, embedded: bool = False,
                 data: Callable[[], tuple[Path, dict[str, Any]]] | None = None, run_artifacts: Path | None = None):
        """data gives the run's data folder and its manifest, the second root of VM step inputs (None: the run has no
        data folder, an input is a repository file).

        approve_node, job_number and embedded let another workflow run the bench steps (rcf-analyze, docs/analyze.md):
        the step name Archon records the owner's answer under (a loop body node is <group>.<node>), the number of the
        run's job, and embedded=True when the host workflow owns the agents' read denials and the run's end, so a
        rejection and finish leave the denials in place and finish does not fail for the host's failed nodes.
        run_artifacts is the run's artifacts folder when this bench's folder is inside it (None: the same folder); an
        ask names its full detail relative to it (detail_path)."""
        self.cwd = Path(rcf.git(cwd or Path.cwd(), "rev-parse", "--show-toplevel")).resolve()
        self.artifacts = (artifacts or Path(os.environ["ARTIFACTS_DIR"])).resolve()
        if self.artifacts == self.cwd or self.cwd in self.artifacts.parents:
            raise ValueError("Run artifacts must live outside the checkout")
        self.artifacts.mkdir(parents=True, exist_ok=True)
        self.run_artifacts = (run_artifacts or self.artifacts).resolve()
        self.run_id = run_id or os.environ["WORKFLOW_ID"]
        if not re.fullmatch(r"[a-z0-9-]{8}[A-Za-z0-9._-]{0,92}", self.run_id):
            raise ValueError("Invalid workflow ID")
        if state is None:
            state = rcf.NativeState(self.cwd, self.run_id)
            state.key = STATE_PREFIX + self.run_id
        self.state = state
        # The Archon command: the run record (the approver) and notices. Tests give None or their own stand-in.
        self.archon = archon if archon is not None else getattr(state, "command", None)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.environ = os.environ if environ is None else environ
        self.live = live or is_live
        if not isinstance(approve_node, str) or not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)*", approve_node):
            raise ValueError("Invalid approve node name")
        if type(job_number) is not int or job_number < 1:
            raise ValueError("The job number must be a whole number from 1")
        self.approve_node, self.job_number, self.embedded = approve_node, job_number, embedded
        self.data = data

    # -- storage
    def detail_path(self, name: str) -> str:
        """The path of this bench's artifact name relative to the run's artifacts: how an ask names its full detail."""
        return (self.artifacts / name).relative_to(self.run_artifacts).as_posix()

    def save(self, name: str, value: Any) -> Path:
        path = self.artifacts / name
        path.parent.mkdir(parents=True, exist_ok=True)
        text = value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False) + "\n"
        path.write_text(text, encoding="utf-8")
        return path

    def read(self, name: str) -> Any:
        return json.loads((self.artifacts / name).read_text(encoding="utf-8"))

    def get(self) -> tuple[int, dict[str, Any]]:
        return self.state.get()

    def update(self, **fields: Any) -> dict[str, Any]:
        revision, value = self.state.get()
        value.update(fields)
        self.state.put(revision, value)
        return value

    def notice(self, key: str, text: str, **labels: Any) -> None:
        """One Archon notice per key: states, counts, step numbers and command ids only. A notice never fails a gate."""
        if not self.archon:
            return
        try:
            revision, state = self.state.get()
            sent = state.get("notices") or []
            if key in sent:
                return
            argv = [*self.archon, "workflow", "notice", text]
            for name, value in labels.items():
                if value is not None:
                    argv += ["--label", name + "=" + str(value)]
            if rcf.execute(argv, self.cwd, timeout=30)["exit_code"] == 0:
                state["notices"] = (sent + [key])[-rcf.NOTICES_KEPT:]
                self.state.put(revision, state)
        except Exception:  # noqa: BLE001 - see the docstring
            pass

    def context(self) -> dict[str, Any]:
        context = self.get()[1].get("context")
        if not isinstance(context, dict):
            raise ValueError("The bench run is not initialized")
        return context

    def policy(self) -> dict[str, Any]:
        return self.context()["bench"]

    def pause(self, seconds: float) -> None:
        """Wait between two tries of vm-start. Tests replace it with a step of their clock."""
        time.sleep(seconds)

    # -- machine values: named by the policy, read from the environment, never stored
    def env_value(self, policy: dict[str, Any], key: str) -> str:
        name = policy[key]
        value = self.environ.get(name, "").strip()
        if not value:
            raise ValueError(rcf.unset_machine_variable(name, "bench " + key))
        return value

    def host(self, policy: dict[str, Any] | None = None) -> str:
        policy = policy or self.policy()
        try:
            return remote.check_alias(self.env_value(policy, "host_env"))
        except ValueError as exc:
            raise ValueError(str(exc).replace("The bench host alias", policy["host_env"])) from None

    def folder(self, policy: dict[str, Any], key: str) -> str:
        """The bench host folder in the variable that the policy's key names."""
        try:
            return remote.check_path(self.env_value(policy, key)).rstrip("/")
        except ValueError as exc:
            raise ValueError(policy[key] + ": " + str(exc)) from None

    def jobs(self, policy: dict[str, Any] | None = None) -> str:
        return self.folder(policy or self.policy(), "jobs_env")

    def checkout(self) -> tuple[str, str]:
        """The project's clone on the bench host: (the checkouts folder, the clone's name in it)."""
        return self.folder(self.policy(), "checkouts_env"), rcf.bench_checkout_name(self.cwd, self.context())

    def job_dir(self, job_id: str) -> str:
        if not bench.JOB_ID.fullmatch(job_id):
            raise ValueError("Invalid job ID")
        return self.jobs() + "/" + job_id

    def job_key(self) -> Path:
        """The job signing key (bench.JOB_KEY_ENV): a regular file only its owner can read. The errors name the
        variable, never the path."""
        value = self.environ.get(bench.JOB_KEY_ENV, "").strip()
        if not value:
            raise ValueError(rcf.unset_machine_variable(bench.JOB_KEY_ENV, "the key that signs the VM agent's jobs"))
        key = Path(value).expanduser()
        try:
            mode = key.lstat().st_mode
        except OSError:
            raise ValueError(bench.JOB_KEY_ENV + ": the job signing key does not exist") from None
        if not stat.S_ISREG(mode):
            raise ValueError(bench.JOB_KEY_ENV + ": the job signing key must be a regular file, not a link")
        if mode & 0o077:
            raise ValueError(bench.JOB_KEY_ENV + ": the job signing key must have mode 0600 or stricter")
        return key

    def job_key_problems(self, required: bool) -> list[str]:
        """Empty when the job key signs, or when it is not set and not required."""
        if not required and not self.environ.get(bench.JOB_KEY_ENV, "").strip():
            return []
        try:
            sign_job(self.job_key(), b"radio-cps-factory job key check\n")
        except ValueError as exc:
            return [str(exc)]
        return []

    def run_commit(self) -> str:
        """The run's start commit, which {checkout} and the repository inputs come from: HEAD when the bench context is
        made."""
        return rcf.git(self.cwd, "rev-parse", "--verify", "HEAD^{commit}")

    # -- input files of VM steps: a path relative to the data folder or to the repository at the run's commit
    def repository_entry(self, path: str) -> tuple[str, int] | None:
        """(mode, bytes) of path in the tree of the run's commit, or None. The checkout's working files do not count."""
        listed = rcf.git(self.cwd, "--literal-pathspecs", "ls-tree", "-l", "-z", self.context()["commit"], "--", path)
        for entry in listed.split("\0"):
            facts, _, name = entry.partition("\t")
            if name == path:
                mode, _, _, size = facts.split()
                return mode, int(size) if size.isdigit() else 0
        return None

    def input_bytes(self, root: str, path: str) -> bytes:
        """The content of an input from its root. A repository input is the blob of the run's commit. A data input is a
        regular file with no symbolic link on its way from the data folder, read to at most INPUT_MAX_BYTES + 1 bytes."""
        if root == "repository":
            got = subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "cat-file", "blob",
                                  self.context()["commit"] + ":" + path], cwd=self.cwd, capture_output=True, timeout=60)
            if got.returncode != 0:
                raise ValueError("Input " + path + " cannot be read from the repository")
            return got.stdout
        file = self.data()[0]
        try:
            for part in path.split("/"):
                file = file / part
                if file.is_symlink():
                    raise ValueError("Input " + path + " names a symbolic link")
            if not file.is_file():
                raise ValueError("Input " + path + " is not a file in the data folder")
            with file.open("rb") as handle:
                return handle.read(bench.INPUT_MAX_BYTES + 1)
        except OSError:  # its message names the data folder, which stays out of problems and run records
            raise ValueError("Input " + path + " cannot be read from the data folder") from None

    def resolve_input(self, path: str, manifest: dict[str, Any]) -> dict[str, Any]:
        """The record {path, root, name, sha256, bytes} of one input; ValueError when neither or both roots hold it, or
        what holds it is no file that may go to the VM."""
        tracked = self.repository_entry(path)
        listed = manifest.get(path)
        if tracked and listed:
            raise ValueError("Input " + path + " names a file in both the data folder and the repository")
        if not tracked and not listed:
            raise ValueError("Input " + path + (" is neither in the data folder's manifest nor" if self.data else
                             ": the run has no data folder and the file is not") + " tracked at the run's commit")
        if tracked:
            root, (mode, size) = "repository", tracked
            if mode == "120000":
                raise ValueError("Input " + path + " names a symbolic link")
            if mode not in ("100644", "100755"):
                raise ValueError("Input " + path + " is not a file")
        else:
            root, size = "data", listed["bytes"]
            if listed.get("link"):
                raise ValueError("Input " + path + " names a symbolic link")
        if size > bench.INPUT_MAX_BYTES:
            raise ValueError("Input " + path + " is larger than " + str(bench.INPUT_MAX_BYTES) + " bytes")
        content = self.input_bytes(root, path)
        digest = hashlib.sha256(content).hexdigest()
        if root == "data" and digest != listed["sha256"]:
            raise ValueError("Input " + path + " changed since the data folder's manifest")
        return {"path": path, "root": root, "name": bench.input_name(path), "sha256": digest, "bytes": len(content)}

    def resolve_inputs(self, plan: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
        """(records, problems) of the inputs of a plan that passed bench.plan_problems."""
        paths = bench.inputs_of(plan)
        manifest = {f["path"]: f for f in self.data()[1]["files"]} if paths and self.data else {}
        records: list[dict[str, Any]] = []
        problems: list[str] = []
        for path in paths:
            try:
                records.append(self.resolve_input(path, manifest))
            except ValueError as exc:
                problems.append(str(exc))
        total = sum(r["bytes"] for r in records)
        if total > bench.INPUTS_MAX_BYTES:
            problems.append("The inputs have " + str(total) + " bytes together; at most " + str(bench.INPUTS_MAX_BYTES))
        return records, problems

    # -- request
    def bench_request(self, data: dict[str, Any]) -> dict[str, Any]:
        """The request of the run for the agents: the run's message, or the title and body of the issue the intake gate
        checked (.shared/intake.py). The agents read this output, never the issue tracker."""
        return intake.request(data, "bench", self.cwd)

    # -- preflight
    def bench_preflight(self, data: dict[str, Any]) -> dict[str, Any]:
        """Before any agent starts: Archon, the bench policy, the machine variables, SSH to the bench host, the jobs
        folder, the VM, and the agents' read denials. Records the bench policy in the run state."""
        problems: list[str] = []
        version = rcf.execute([*(self.archon or ["archon"]), "--version"], self.cwd) if self.archon is not None else None
        if version is not None and (version["exit_code"] != 0 or not rcf.archon_supported(version["stdout"])):
            problems.append("Archon 0.19.x is required")
        policy: dict[str, Any] = {}
        whole: dict[str, Any] = {}
        source: dict[str, Any] = {}
        try:
            whole, source = rcf.load_policy(rcf.checkout_reader(self.cwd))
            if "bench" not in whole:
                raise ValueError("The project policy has no bench key")
            bench.validate_bench(whole["bench"])
            policy = whole["bench"]
        except (OSError, ValueError) as exc:
            problems.append("Bench policy: " + str(exc))
        if policy:
            rounds = math.ceil(bench.setting(policy, "wait_seconds") / bench.setting(policy, "poll_seconds")) + 2
            if rounds > VM_WAIT_ITERATIONS:
                problems.append("Bench wait_seconds / poll_seconds needs " + str(rounds) + " status checks; the vm-wait "
                                "loop allows " + str(VM_WAIT_ITERATIONS) + ". Raise poll_seconds")
            rounds = math.ceil(bench.setting(policy, "queue_wait_seconds") / bench.setting(policy, "poll_seconds")) + 2
            if rounds > QUEUE_ITERATIONS:
                problems.append("Bench queue_wait_seconds / poll_seconds needs " + str(rounds) + " queue checks; the queue "
                                "loop allows " + str(QUEUE_ITERATIONS) + ". Raise poll_seconds or lower queue_wait_seconds")
            problems += self.remote_problems(policy)
            problems += self.job_key_problems(False)
        try:
            denial_settings(self.cwd)
        except ValueError as exc:
            problems.append("Agent read denials: " + str(exc))
        problems += rcf.agent_settings_problems(self.cwd) + self.unprojected_agents()
        ready = not problems
        commands = [{"id": c["id"], "params": c.get("params", {}), "argv": c["argv"]} for c in policy.get("commands", [])]
        result = {"schema_version": 1, "ready": ready, "problems": problems, "policy_digest": rcf.sha(policy) if policy else None,
                  "policy_source": source, "commands": json.dumps(commands, ensure_ascii=False),
                  "agents": json.dumps([a["id"] for a in bench.agents(policy)]), "max_steps": bench.setting(policy, "max_steps") if policy else 0,
                  "vm_check": bool(policy.get("vm_env")), "archon": version["stdout"].strip()[:80] if version else None,
                  "checked_at": rcf.now()}
        self.save("preflight.json", result)
        if not ready:
            raise ValueError("Preflight failed: " + "; ".join(problems))
        revision, state = self.get()
        if not state.get("context"):
            state.update(context={"schema_version": 1, "run_id": self.run_id, "bench": policy,
                                  "policy_digest": result["policy_digest"], "commit": self.run_commit(),
                                  "target_remote": whole.get("target_remote", "origin"), "created_at": rcf.now()}, stage="PLAN")
            self.state.put(revision, state)
        elif state["context"].get("policy_digest") != result["policy_digest"]:
            raise ValueError("The bench policy changed since this run started; start a new run")
        return {"ready": True, "problems": [], "commands": result["commands"], "agents": result["agents"],
                "max_steps": result["max_steps"]}

    def remote_problems(self, policy: dict[str, Any]) -> list[str]:
        try:
            alias, jobs = self.host(policy), self.jobs(policy)
            checkouts = self.folder(policy, "checkouts_env") if policy.get("checkouts_env") else None
            vm = self.env_value(policy, "vm_env") if policy.get("vm_env") else None
            uri = self.env_value(policy, "libvirt_uri_env") if vm is not None and policy.get("libvirt_uri_env") else None
        except (ValueError, KeyError) as exc:
            return [str(exc)]
        if vm is not None and not remote.NAME.fullmatch(vm):
            return [policy["vm_env"] + " must be a libvirt domain name of [A-Za-z0-9._-]"]
        if uri is not None and not LIBVIRT_URI.fullmatch(uri):
            return [policy["libvirt_uri_env"] + " must be a libvirt URI such as qemu:///system"]
        if remote.run(alias, ["true"], PROBE_SECONDS)["exit_code"] != 0:
            return ["SSH to the bench host (" + policy["host_env"] + ") failed"]
        problems = []
        folder = remote.run(alias, ["sh", "-c", '[ -d "$1" ] && [ ! -L "$1" ] && [ -w "$1" ]', "sh", jobs], PROBE_SECONDS)
        if folder["exit_code"] != 0:
            problems.append("The jobs folder (" + policy["jobs_env"] + ") is missing or not writable on the bench host")
        if checkouts is not None:
            # The first sync makes the folder, so it may be absent. Exit 3: no git. Exit 4: no writable folder.
            probe = remote.run(alias, ["sh", "-c", 'command -v git >/dev/null 2>&1 || exit 3; [ -e "$1" ] || [ -L "$1" ] '
                                       '|| exit 0; [ -d "$1" ] && [ -w "$1" ] || exit 4', "sh", checkouts], PROBE_SECONDS)
            if probe["exit_code"] == 3:
                problems.append("The bench host has no git; {checkout} needs it")
            elif probe["exit_code"] != 0:
                problems.append("The checkouts folder (" + policy["checkouts_env"] + ") is not a writable folder on the bench host")
        if vm is not None:
            state = remote.run(alias, ["virsh", *(["-c", uri] if uri else []), "domstate", vm], PROBE_SECONDS)
            found = state["stdout"].strip() if state["exit_code"] == 0 else None
            if bench.agents(policy):
                # vm-start starts a VM that is shut off; any other state is a problem it cannot repair.
                if found not in ("running", "shut off"):
                    problems.append("The VM (" + policy["vm_env"] + ") does not exist on the bench host, or is neither "
                                    "running nor shut off")
            elif found != "running":
                problems.append("The VM (" + policy["vm_env"] + ") is not running on the bench host")
        return problems

    def unprojected_agents(self) -> list[str]:
        path = rcf.pack_root() / "rcf-bench" / "rcf-bench.yaml"
        try:
            missing = rcf.unprojected_agent_nodes(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return ["Cannot check which Claude settings the agents load: " + str(exc)]
        return ["Agent nodes " + ", ".join(missing) + " do not set settingSources: [project]; run the pack as released"] if missing else []

    def bench_denials(self, data: dict[str, Any]) -> dict[str, Any]:
        """Write the agents' read denials into the checkout; again on every resume (always_run)."""
        write_denials(self.cwd)
        return {"written": True}

    # -- plan
    def bench_plan_start(self, data: dict[str, Any]) -> dict[str, Any]:
        """The first node of each planning iteration: round 1, or the next round with the plan gate's problems."""
        self.policy()
        planning = self.get()[1].get("planning") or {}
        number = planning.get("round", 0)
        if not number:
            number = 1
        elif planning.get("checked") == number and planning.get("status") == "REWORK":
            number += 1
        elif planning.get("checked") == number:
            return {"plan": False, "round": number, "brief": "none"}
        if number > PLAN_ROUNDS:
            return {"plan": False, "round": number, "brief": "none"}
        brief = "none: this is the first plan" if number == 1 else json.dumps(
            {"round": number, "of": PLAN_ROUNDS, "previous_plan": str(self.artifacts / "plans" / (str(number - 1) + ".json")),
             "problems": planning.get("problems", [])}, ensure_ascii=False)
        self.update(planning={**planning, "round": number})
        return {"plan": True, "round": number, "brief": brief}

    def bench_plan_check(self, data: dict[str, Any]) -> dict[str, Any]:
        """Check the plan against the bench policy (bench.plan_problems), the node timeouts and the input files. PASS
        records each input's content by hash, which the owner approves and dispatch copies. REWORK with
        the problems, or STOPPED after PLAN_ROUNDS plans. A plan with an empty steps list stops at once: the planner returns
        one when a fact the batch needs is missing, and a rework could only guess it."""
        policy = self.policy()
        plan = as_object(data.get("report"))
        planning = self.get()[1].get("planning") or {}
        number = planning.get("round", 1)
        saved = self.save("plans/" + str(number) + ".json", plan if plan is not None else {})
        empty = isinstance(plan, dict) and plan.get("steps") == []
        inputs: list[dict[str, Any]] = []
        if empty:
            problems = ["The planner returned no steps: a fact the batch needs is missing; the summary in " + str(saved)
                        + " says which"]
        else:
            problems = bench.plan_problems(plan, policy)
            if not problems:
                problems = timing_problems(plan, policy)
            if not problems:
                inputs, problems = self.resolve_inputs(plan)
        problems = problems[:PROBLEMS_MAX]
        if not problems:
            status = "PASS"
            self.save("plan.json", plan)
        else:
            status = "STOPPED" if empty or number >= PLAN_ROUNDS else "REWORK"
        self.update(planning={**planning, "round": number, "checked": number, "status": status, "problems": problems,
                              **({"digest": rcf.sha(plan), "inputs": inputs} if status == "PASS" else {})})
        return {"status": status, "done": status != "REWORK", "round": number, "problems": problems}

    def bench_plan_result(self, data: dict[str, Any]) -> dict[str, Any]:
        """The route after the planning loop, from the run state: PASS with the owner's ask, or STOPPED. The ask is
        plain text (.shared/ask.py); its full detail is batch.txt, the whole batch, which nothing posts. The approval
        binds to the plan's digest, never to the ask. data: closing, one sentence the ask adds as its reason and batch.txt
        after the summary, so a shortened ask never loses it; on_reject,
        the sentences that replace "Reject to stop the run." (rcf-analyze, docs/analyze.md)."""
        policy = self.policy()
        planning = self.get()[1].get("planning") or {}
        if planning.get("status") != "PASS":
            reason = ("The plan still had problems after " + str(planning.get("checked", PLAN_ROUNDS)) + " plans: " + "; ".join(planning.get("problems", []))[:600]
                      if planning.get("status") in ("STOPPED", "REWORK") else "The planning loop ended without a plan")
            self.update(stage="STOPPED", stopped=reason)
            return {"status": "STOPPED", "reason": reason, "ask": "", "plan_file": "", "digest": "", "vm_start": False}
        plan = self.read("plan.json")
        digest = rcf.sha(plan)
        if digest != planning.get("digest") or bench.plan_problems(plan, policy):
            raise ValueError("The plan changed after its check")
        if numbered(plan, "vm"):
            # Dispatch signs the job; without a usable key the owner learns it here, before the approval.
            problems = self.job_key_problems(True)
            if problems:
                self.update(stage="STOPPED", stopped=problems[0])
                return {"status": "STOPPED", "reason": problems[0], "ask": "", "plan_file": "", "digest": "",
                        "vm_start": False}
        closing = str(data.get("closing") or "")
        text = batch_text(self.run_id, plan, policy, digest, planning["inputs"], self.context()["commit"], closing)
        self.save("batch.txt", text + "\n")
        steps = plan["steps"]
        agent = bench.plan_agent(plan, policy) if numbered(plan, "vm") else ""
        # Second, so that a shortened ask loses it last.
        checkout = ("Approval also sends this repository at commit " + self.context()["commit"] + ", with its history, to the "
                    "bench host, and the batch runs on that commit. ") if plan_uses(plan, policy, "checkout") else ""
        owner = ask.ask_text(
            "A bench batch of " + str(len(steps)) + " steps needs your approval (digest " + digest[:16] + "). " + checkout + "Approve to "
            "run it on the bench host and in the VM exactly as written in the full detail; the VM agent will not ask "
            "again. " + str(data.get("on_reject") or "Reject to stop the run.") + " Your text is recorded, not executed.",
            [closing], [], summary=plan.get("summary", ""),
            counted=("steps", ["Step " + str(n) + ", " + (
                ("bench host before the VM job: " if s["phase"] == "before" else "bench host after the VM job: ") + s["id"]
                if s["kind"] == "command" else "VM agent" + (" " + agent if agent else "") + ": " + s["text"])
                for n, s in enumerate(steps, 1)]),
            detail=ask.artifact_detail(self.detail_path("batch.txt"))["detail"])
        self.update(stage="APPROVAL")
        self.notice("plan", "Bench batch planned: " + str(len(plan["steps"])) + " steps; the owner's approval is next",
                    stage="plan", status="pass")
        # The route of vm-start comes from the checked plan and the policy, never from an agent's output.
        return {"status": "PASS", "reason": "The plan passed the plan gate", "ask": owner,
                "plan_file": str(self.artifacts / "plan.json"), "digest": digest,
                "vm_start": bool(numbered(plan, "vm")) and bool(bench.agents(policy))}

    # -- approval and dispatch
    def run_record(self) -> dict[str, Any]:
        """This run as Archon records it, with its events (read-only)."""
        if not self.archon:
            raise ValueError("No Archon command to read the run's approval from")
        got = rcf.execute([*self.archon, "workflow", "get", self.run_id, "--json", "--verbose", "--events"], self.cwd, 60)
        if got["exit_code"] != 0:
            raise ValueError("Reading the run's approval from Archon failed")
        try:
            record = json.loads(got["stdout"])
        except ValueError:
            raise ValueError("Archon's run record is not JSON") from None
        if not isinstance(record, dict):
            raise ValueError("Archon's run record is not an object")
        return record

    def approval(self, decision: Any) -> dict[str, Any]:
        """The owner's answer at the approve node, as Archon recorded it (event wait_answered): it must agree with the
        node's output. The approver is the name Archon recorded; when it recorded none, the channel it came through."""
        if not isinstance(decision, dict) or decision.get("decision") not in ("approve", "reject"):
            raise ValueError("The approve node gave no decision")
        events = [e for e in self.run_record().get("events") or [] if isinstance(e, dict)
                  and e.get("event_type") == "wait_answered" and e.get("step_name") == self.approve_node]
        if not events:
            raise ValueError("Archon has no recorded answer of the approve node")
        last = max(events, key=lambda e: (e.get("event_order") or 0, str(e.get("created_at"))))
        data = last.get("data") if isinstance(last.get("data"), dict) else {}
        answer = data.get("answer") if isinstance(data.get("answer"), dict) else {}
        if answer.get("decision") != decision["decision"] or str(answer.get("text") or "") != str(decision.get("text") or ""):
            raise ValueError("The approve node's output does not match Archon's record of the answer")
        by = data.get("by") if isinstance(data.get("by"), dict) else {}
        via = str(data.get("via") or "unknown")
        if isinstance(by.get("declared"), str) and by["declared"].strip():
            name = by["declared"].strip()
        elif isinstance(by.get("userId"), str) and by["userId"].strip():
            name = "user " + by["userId"].strip()
        else:
            name = "the owner (answered via " + via + "; Archon recorded no name)"
        at = str(last.get("created_at") or "")
        try:
            at = iso(parse_time(at))
        except ValueError:
            at = iso(self.clock())
        return {"decision": decision["decision"], "approved_by": name[:200], "via": via, "at": at,
                "occurrence": data.get("occurrence"), "text": str(decision.get("text") or "")}

    # -- VM and VM agent start
    def virsh(self, policy: dict[str, Any], *args: str, timeout: int = PROBE_SECONDS) -> dict[str, Any]:
        uri = self.env_value(policy, "libvirt_uri_env") if policy.get("libvirt_uri_env") else None
        if uri is not None and not LIBVIRT_URI.fullmatch(uri):
            raise ValueError(policy["libvirt_uri_env"] + " must be a libvirt URI such as qemu:///system")
        return remote.run(self.host(policy), ["virsh", *(["-c", uri] if uri else []), *args], timeout)

    def domstate(self, policy: dict[str, Any], vm: str) -> str | None:
        """The domain's state, or None when virsh failed."""
        got = self.virsh(policy, "domstate", vm)
        return got["stdout"].strip() if got["exit_code"] == 0 else None

    def guest(self, policy: dict[str, Any], vm: str, command: dict[str, Any]) -> Any:
        """One QEMU guest agent command through virsh. Returns the "return" member of the answer; a GuestError
        otherwise. Nothing of the answer goes into the error text."""
        got = self.virsh(policy, "qemu-agent-command", vm, json.dumps(command), timeout=GUEST_CALL_SECONDS)
        if got["exit_code"] != 0:
            raise GuestError("The guest agent did not answer")
        try:
            answer = json.loads(got["stdout"])
        except ValueError:
            raise GuestError("The guest agent gave an answer that is not JSON") from None
        if not isinstance(answer, dict) or "return" not in answer:
            raise GuestError("The guest agent gave an unexpected answer")
        return answer["return"]

    def guest_powershell(self, policy: dict[str, Any], vm: str, script: str, deadline: datetime) -> str:
        """Run a PowerShell script in the guest and return its output as text. A GuestError when it did not exit
        with 0 before the deadline, or its answer is malformed."""
        started = self.guest(policy, vm, {"execute": "guest-exec", "arguments": {
            "path": POWERSHELL, "arg": ["-NoProfile", "-NonInteractive", "-Command", script], "capture-output": True}})
        pid = started.get("pid") if isinstance(started, dict) else None
        if type(pid) is not int:
            raise GuestError("The guest agent started no command")
        while True:
            status = self.guest(policy, vm, {"execute": "guest-exec-status", "arguments": {"pid": pid}})
            if not isinstance(status, dict) or not isinstance(status.get("exited"), bool):
                raise GuestError("The guest agent gave a malformed command status")
            if status["exited"]:
                break
            if self.clock() >= deadline:
                raise GuestError("A command in the VM did not end in time")
            self.pause(EXEC_PAUSE_SECONDS)
        if status.get("exitcode") != 0:
            raise GuestError("A command in the VM failed")
        data = status.get("out-data", "")
        try:
            return base64.b64decode(data if isinstance(data, str) else "", validate=True).decode("utf-8-sig")
        except (ValueError, UnicodeError):
            raise GuestError("A command in the VM gave output that is not text") from None

    def read_task(self, policy: dict[str, Any], vm: str, task_name: str, deadline: datetime) -> dict[str, Any] | None:
        """The agent task's State, RunLevel and LogonType as enum names, and Admin: whether its user is a member of the
        local Administrators group. None when the task does not exist."""
        text = self.guest_powershell(policy, vm, task_script(task_name), deadline)
        try:
            found = json.loads(text)
        except ValueError:
            raise GuestError("The task description is not JSON") from None
        if not isinstance(found, dict) or not isinstance(found.get("found"), bool):
            raise GuestError("The task description is malformed")
        if not found["found"]:
            return None
        words = {key: found.get(key) for key in ("State", "RunLevel", "LogonType")}
        if not all(isinstance(v, str) and TASK_WORD.fullmatch(v) for v in words.values()) or not isinstance(
                found.get("Admin"), bool):
            raise GuestError("The task description is malformed")
        return {**words, "Admin": found["Admin"]}

    def vm_tools_wanted(self, policy: dict[str, Any]) -> tuple[str, str, str] | None:
        """For a policy with vm_tools: (relative path, SHA256 of that file in this run's checkout, the VM folder of
        the fingerprints). None without vm_tools. ValueError when the file or the host setting is missing."""
        relative = policy.get("vm_tools")
        if relative is None:
            return None
        sha = bench.file_sha256(bench.vm_tools_file(self.cwd, relative))
        value = self.environ.get(bench.VM_TOOLS_DIR_ENV, "").strip()
        if not value:
            raise ValueError(rcf.unset_machine_variable(bench.VM_TOOLS_DIR_ENV,
                                                        "the VM folder of the tools fingerprints, for the policy's vm_tools"))
        return relative, sha, bench.vm_tools_dir(value)

    def vm_tools_check(self, policy: dict[str, Any], vm: str, tools: tuple[str, str, str], deadline: datetime,
                       retry: bool) -> None:
        """Read-only: the VM must hold <sha256>.applied for the policy's vm_tools file. Never installs. retry: the VM
        was started by this run, so PowerShell may need a moment (tried again within the deadline)."""
        relative, sha, folder = tools
        while True:
            try:
                answer = self.guest_powershell(policy, vm, fingerprint_script(folder, sha), deadline).strip()
                break
            except GuestError as exc:
                if not retry or self.clock() >= deadline:
                    raise ValueError("Checking the VM tools failed: " + str(exc)) from None
                self.pause(GUEST_PAUSE_SECONDS)
        if answer == "present":
            return
        if answer != "absent":
            raise ValueError("Checking the VM tools failed: the answer has an unknown form")
        raise ValueError("The VM tools are not applied: the VM has no fingerprint " + bench.fingerprint_name(sha) + " for vm_tools "
                         + relative + " (the file changed, or it was never applied). Apply it, then start the batch "
                         "again: python3 " + bench.VM_TOOLS_HELPER + " <path of " + relative + " in the target checkout>")

    def bench_vm_start(self, data: dict[str, Any]) -> dict[str, Any]:
        """Before dispatch, for a batch with a VM step and a policy with agents: start the VM when it is shut off,
        wait for the QEMU guest agent, check the VM agent's scheduled task (it must run with highest privileges, in the
        user's interactive session) and start it unless it runs. Every step is idempotent: the VM and the agent stay
        up when the run ends, and the next batch reuses them. Only the gate's own reads decide; fails closed."""
        revision, state = self.get()
        if state.get("agent_start"):
            return state["agent_start"]  # a resume: the agent was started
        policy = self.policy()
        planning = state.get("planning") or {}
        if planning.get("status") != "PASS":
            raise ValueError("No plan passed the plan gate")
        plan = self.read("plan.json")
        if rcf.sha(plan) != planning.get("digest") or bench.plan_problems(plan, policy):
            raise ValueError("The plan changed after its check")
        agent = bench.plan_agent(plan, policy)
        if not numbered(plan, "vm") or agent is None:
            raise ValueError("The batch has no VM step, or the policy names no VM agent (agents): there "
                             "is nothing to start")
        task_name = {a["id"]: a["task"] for a in bench.agents(policy)}[agent]
        what = "The VM agent task of " + agent + " (agents)"
        approval = self.approval(as_object(data.get("decision")))
        if approval["decision"] != "approve":
            raise ValueError("The owner did not approve the batch")
        vm = self.env_value(policy, "vm_env")
        if not remote.NAME.fullmatch(vm):
            raise ValueError(policy["vm_env"] + " must be a libvirt domain name of [A-Za-z0-9._-]")
        tools = self.vm_tools_wanted(policy)  # before the VM starts: a missing file or setting needs no VM
        begin = self.clock()
        deadline = begin + timedelta(seconds=bench.setting(policy, "agent_start_seconds"))
        window = "agent_start_seconds (" + str(bench.setting(policy, "agent_start_seconds")) + ")"
        vm_started = agent_started = False
        domain = self.domstate(policy, vm)
        if domain == "shut off":
            if self.virsh(policy, "start", vm)["exit_code"] == 0:
                vm_started = True
            elif self.domstate(policy, vm) != "running":  # started by someone else in the meantime: go on
                raise ValueError("Starting the VM (" + policy["vm_env"] + ") failed")
        elif domain != "running":
            raise ValueError("The VM (" + policy["vm_env"] + ") is neither running nor shut off")
        while True:  # the guest agent answers when Windows is up
            try:
                self.guest(policy, vm, {"execute": "guest-ping"})
                break
            except GuestError:
                if self.clock() >= deadline:
                    raise ValueError("The guest agent in the VM did not answer within " + window
                                     + ". Check that the QEMU guest agent is installed and running in the VM") from None
                self.pause(GUEST_PAUSE_SECONDS)
        if tools is not None:
            self.vm_tools_check(policy, vm, tools, deadline, vm_started)
        while True:
            try:
                task = self.read_task(policy, vm, task_name, deadline)
                break
            except GuestError as exc:
                # Right after a boot the Task Scheduler may not be ready: retry, but only for a VM this run started.
                if not vm_started or self.clock() >= deadline:
                    raise ValueError("Reading " + what[0].lower() + what[1:] + " failed: " + str(exc)) from None
                self.pause(GUEST_PAUSE_SECONDS)
        if task is None:
            raise ValueError(what + " does not exist in the VM; register it once (docs/bench-agent.md)")
        if task["RunLevel"] != "Highest":
            raise ValueError(what + " must run with highest privileges; the vendor software "
                             "needs administrator rights")
        if task["Admin"] is not True:
            raise ValueError(what + " must run as a member of the local Administrators group: "
                             "highest privileges elevate only an administrator, and the vendor software needs "
                             "administrator rights")
        if task["LogonType"] != "Interactive":
            raise ValueError(what + " must run only when the user is logged on (interactive "
                             "logon): the vendor software needs the user's desktop")
        if task["State"] == "Disabled":
            raise ValueError(what + " is disabled")
        if task["State"] != "Running":
            try:
                self.guest_powershell(policy, vm, task_script(task_name, start=True), deadline)
            except GuestError as exc:
                raise ValueError("Starting " + what[0].lower() + what[1:] + " failed: " + str(exc)) from None
            agent_started = True
            while True:
                self.pause(GUEST_PAUSE_SECONDS)
                try:
                    task = self.read_task(policy, vm, task_name, deadline)
                except GuestError:
                    task = None
                if task is not None and task["State"] == "Running":
                    break
                if self.clock() >= deadline:
                    raise ValueError(what + " did not reach the state Running within " + window
                                     + ". Check that autologon is set up in the VM: the task runs only when its user "
                                     "is logged on")
        seconds = max(0, int((self.clock() - begin).total_seconds()))
        result = {"agent": agent, "vm_started": vm_started, "agent_started": agent_started, "run_level": task["RunLevel"],
                  "logon_type": task["LogonType"], "seconds": seconds}
        self.save("vm-start.json", result)
        self.update(agent_start=result)
        self.notice("vm-start", "Bench VM agent running: VM " + ("started" if vm_started else "already up") + ", agent "
                    + ("started" if agent_started else "already running") + ", " + str(seconds) + " seconds",
                    stage="vm-start", status="running")
        return result

    # -- the bench queue
    def queue_holder(self, alias: str, jobs: str) -> str | None:
        """The run ID in the bench lock's owner file, for a message; None when there is none or it cannot be read."""
        try:
            raw = remote.read_file(alias, remote.lock_path(jobs) + "/" + remote.LOCK_OWNER, remote.LOCK_OWNER_MAX)
            return remote.lock_holder(raw) if raw is not None else None
        except ValueError:
            return None

    def queue_drop(self, alias: str, jobs: str, queue: dict[str, Any]) -> bool:
        """Remove this run's own ticket. True when it is gone; False when the removal failed (finish tries again)."""
        try:
            remote.remove_file(alias, remote.queue_path(jobs), queue["ticket"])
            return True
        except ValueError:
            return False

    def clean_stale(self, alias: str, jobs: str, took: dict[str, Any]) -> None:
        """A stale lock was removed (its owner run has ended): cancel and remove the job of its owner file and record it
        (bench_job_stale_removed, _failed, _refused) in the run state. Nothing is touched for a job_id that is no job
        folder name. A failure is recorded, not raised: the lock is already gone."""
        if not (took.get("stale_jobs") or took.get("stale_jobs_refused")):
            return
        record = remote.stale_job_record(remote.clean_stale_jobs(alias, jobs, took))
        if record:
            self.update(**record)

    def clean_orphans(self, alias: str, jobs: str, holder_job: str | None) -> None:
        """This run holds the bench lock: remove the job folders of ended runs that no gate cleaned (a failed finish,
        remote.scan_orphan_jobs) and record it (bench_job_orphan_removed, _failed, _refused, _scan_failed). A failure
        is recorded, not raised."""
        record = remote.orphan_job_record(remote.scan_orphan_jobs(alias, jobs, self.run_id, holder_job, self.live))
        if record:
            self.update(**record)

    def bench_queue_check(self, data: dict[str, Any]) -> dict[str, Any]:
        """One check of this run's place in the bench queue (docs/bench.md, "The bench queue"). The first call checks
        the owner's approval and records the ticket's name and time; every call makes sure the ticket exists, drops
        the tickets of runs that have ended, and takes the bench lock when this ticket is the oldest and the lock is
        free. Then the ticket goes and the lock stays with this run for dispatch. Otherwise the run waits (waiting,
        next_at). At queue_wait_seconds after the first call the check fails. Notices carry counts only."""
        policy = self.policy()
        queue = self.get()[1].get("queue")
        if isinstance(queue, dict) and queue.get("state") == "ready":
            return {"state": "ready", "waiting": False, "position": 0, "next_at": "",
                    "reason": "This run holds the bench lock"}  # a resume: the lock was taken
        now = self.clock()
        if not isinstance(queue, dict):
            approval = self.approval(as_object(data.get("decision")))
            if approval["decision"] != "approve":
                raise ValueError("The owner did not approve the batch")
            queue = {"ticket": remote.ticket_name(now, self.run_id), "queued_at": iso(now), "checks": 0,
                     "state": "queued", "position": None, "ticket_removed": False, "lock": False}
        # Recorded before the ticket exists: a resume reuses this ticket name and never makes a second ticket.
        queue["checks"] += 1
        self.update(stage="QUEUE", queue=queue)
        alias, jobs = self.host(policy), self.jobs(policy)
        wait = bench.setting(policy, "queue_wait_seconds")
        deadline = parse_time(queue["queued_at"]) + timedelta(seconds=wait)
        next_at = iso(max(now + timedelta(seconds=1), min(now + timedelta(seconds=bench.setting(policy, "poll_seconds")), deadline)))

        def expire(holder: str | None) -> None:
            queue.update(state="expired", ticket_removed=self.queue_drop(alias, jobs, queue))
            self.update(queue=queue)
            self.notice("queue-expired", "Bench queue wait ended after " + str(wait) + " seconds",
                        stage="queue", status="expired")
            raise ValueError("The bench queue wait ended after " + str(wait) + " seconds (queue_wait_seconds): "
                             + ("run " + holder + " holds the bench lock" if holder else "the bench lock was not free in turn")
                             + ". Start the batch again when the bench is free, or raise queue_wait_seconds")

        if remote.run(alias, ["true"], PROBE_SECONDS)["exit_code"] != 0:
            if now >= deadline:
                expire(None)
            queue["state"] = "unreachable"
            self.update(queue=queue)
            return {"state": "unreachable", "waiting": True, "position": queue["position"] if queue["position"] is not None else 0,
                    "next_at": next_at, "reason": "The bench host did not answer"}
        folder = remote.queue_path(jobs)
        names = remote.list_names(alias, folder)
        if queue["ticket"] not in names:
            remote.make_dir(alias, folder)
            created = {"run_id": self.run_id, "created_at": queue["queued_at"]}
            remote.write_file(alias, folder + "/" + queue["ticket"], (json.dumps(created, sort_keys=True) + "\n").encode("utf-8"))
            names = remote.list_names(alias, folder)  # list again: this ticket takes its place among the others
            if queue["ticket"] not in names:
                raise ValueError("The queue ticket was written but cannot be found on the bench host")
        older = 0
        for name in names:
            run = remote.ticket_run(name)
            if run is None or run == self.run_id or name > queue["ticket"]:
                continue  # not a ticket, this run's own, or a later arrival
            if self.live(run):
                older += 1
            else:
                try:  # a run that has ended: its ticket is stale and goes, like a stale lock
                    remote.remove_file(alias, folder, name)
                except ValueError:
                    pass
        holder = None
        if older == 0:
            owner = {"run_id": self.run_id, "job_id": None, "purpose": LOCK_PURPOSE, "taken_at": iso(now)}
            attempt = remote.try_lock(alias, jobs, owner, self.live)
            self.clean_stale(alias, jobs, attempt)
            if attempt["taken"]:
                self.clean_orphans(alias, jobs, None)
                queue.update(state="ready", position=0, lock=True)
                self.update(queue=queue)
                queue.update(ticket_removed=self.queue_drop(alias, jobs, queue))
                self.update(queue=queue)
                if attempt["stale_removed"]:
                    self.update(queue_stale_removed=attempt["stale_removed"])
                if queue["checks"] > 1:
                    self.notice("queue-ready", "Bench batch left the queue after " + str(queue["checks"]) + " checks: the bench lock is taken",
                                stage="queue", status="ready")
                return {"state": "ready", "waiting": False, "position": 0, "next_at": "",
                        "reason": "This run is the oldest in the queue and took the bench lock"}
            holder = attempt["holder"]
        if now >= deadline:
            expire(holder or self.queue_holder(alias, jobs))
        previous = queue["position"]
        queue.update(state="queued", position=older)
        self.update(queue=queue)
        if previous != older:
            self.notice("queue-" + str(older), "Bench batch queued: " + (str(older) + " runs ahead" if older else "next in line, waiting for the bench lock"),
                        stage="queue", status="queued", position=older)
        return {"state": "queued", "waiting": True, "position": older, "next_at": next_at,
                "reason": (str(older) + " runs ahead in the queue") if older else "The bench lock is not free"}

    def bench_dispatch(self, data: dict[str, Any]) -> dict[str, Any]:
        """After the owner's answer: a rejection ends the batch here. An approval takes the bench lock,
        brings the project's clone to the run's start commit (for a command that uses {checkout}), makes the job folder
        (for a VM step, or a command that uses {job}), runs the before steps on the bench host and, for a VM step, writes
        the job for the VM agent: signed first, then written as the inputs in in/, SHEET.md, JOB.sig and JOB.json last.
        Each input must still have the content the owner approved, here and in its copy on the bench host.
        A resume after a failed attempt first ends that attempt's job folder (end_job) and stops when it cannot."""
        revision, state = self.get()
        if state.get("dispatch"):
            return state["dispatch"]  # a resume: the batch was dispatched
        policy = self.policy()
        planning = state.get("planning") or {}
        if planning.get("status") != "PASS":
            raise ValueError("No plan passed the plan gate")
        plan = self.read("plan.json")
        if rcf.sha(plan) != planning.get("digest") or bench.plan_problems(plan, policy):
            raise ValueError("The plan changed after its check")
        approval = self.approval(as_object(data.get("decision")))
        self.save("approval.json", approval)
        if approval["decision"] != "approve":
            result = {"approved": False, "vm": False, "job_id": "", "steps_run": 0,
                      "reason": "The owner rejected the batch"}
            self.update(stage="REJECTED", approval=approval, dispatch=result)
            if not self.embedded:
                remove_denials(self.cwd)
            self.notice("approval", "Bench batch rejected by the owner", stage="approval", status="rejected")
            return result
        if state.get("started"):
            # An earlier attempt failed. Its job folder goes first, and only with its files copied: finish may have
            # failed to copy them, or did not run. Until then the record stays, so each resume tries the copy again.
            if state.get("job_folder"):
                try:
                    self.end_job(state)
                except (ValueError, OSError) as exc:
                    # The way to go on before the cause: result cuts the text of a failed node.
                    raise ValueError("This attempt did not start: the job folder of the earlier attempt could not be copied "
                                     "and removed. Fix the cause and resume. Or copy the files by hand, remove the folder, "
                                     "then resume. Cause: " + str(exc)
                                     + kept_text([] if self.job_copied() else [state["started"]["job_id"]])) from exc
            # Then this attempt starts from a clean record.
            attempt = state.get("attempt", 1) + 1
            if (self.artifacts / "job").exists():
                (self.artifacts / "job").rename(self.artifacts / ("job-attempt-" + str(attempt - 1)))
            for key in ("job", "job_folder", "vm", "collect", "lock", "ran_before", "ran_after", "after_started",
                        "checkout", "steps_started", "finished"):
                state.pop(key, None)
            state["attempt"] = attempt
            self.state.put(revision, state)
        # Before the lock and the job folder: a changed input stops the batch before it acts on the bench.
        inputs = [(item, self.approved_input(item)) for item in planning["inputs"]]
        now = self.clock()
        job = bench.job_document(self.run_id, self.job_number, plan, approval["approved_by"], now, bench.setting(policy, "wait_seconds"),
                                 bench.plan_agent(plan, policy), planning["inputs"])
        job["approved_at"] = approval["at"]
        vm = bool(numbered(plan, "vm"))
        job_data, sheet_data = bench.job_bytes(job), bench.sheet_text(job).encode("utf-8")
        # Before the job folder and the before steps: a key that cannot sign stops the batch before it acts on the bench.
        signature = sign_job(self.job_key(), job_data + sheet_data) if vm else b""
        alias, jobs = self.host(policy), self.jobs(policy)
        # Recorded before the lock: finish releases it (only while this run holds it) also when dispatch fails.
        self.update(approval=approval, stage="DISPATCH", started={"job_id": job["job_id"], "at": iso(now), "vm": vm})
        owner = {"run_id": self.run_id, "job_id": job["job_id"], "purpose": LOCK_PURPOSE, "taken_at": iso(now)}
        taken = remote.take_lock(alias, jobs, owner, self.live, bench.setting(policy, "lock_wait_seconds"))
        self.update(lock={"taken_at": iso(now), "stale_removed": taken.get("stale_removed")})
        self.clean_stale(alias, jobs, taken)
        self.clean_orphans(alias, jobs, job["job_id"])
        if plan_uses(plan, policy, "checkout"):
            commit = self.context()["commit"]
            why = rcf.sync_bench_checkout(self.cwd, alias, *self.checkout(), commit)
            if why:
                raise ValueError("The bench checkout could not be brought to commit " + commit[:12] + ": " + why
                                 + ". No bench command ran")
            self.update(checkout={"commit": commit, "synced_at": rcf.now()})
        folder = self.job_dir(job["job_id"])
        if needs_job_folder(plan, policy):
            # Before the before steps, so what they put in the folder stays. A folder that is there already fails
            # dispatch: only end_job removes one. Recorded first: finish removes it also after a failure.
            self.update(job_folder=True)
            made = remote.run(alias, ["sh", "-c", 'mkdir -- "$1"', "sh", folder], 300)
            if made["exit_code"] != 0:
                raise remote.failure(made, "Making the job folder failed")
        # Recorded first: from here on finish runs the after steps, to clean up what a before step began.
        self.update(steps_started=True)
        ran = self.run_steps(plan, "before", job["job_id"])
        failed = [r for r in ran if r["exit_code"] != 0]
        if failed:
            raise ValueError("Step " + str(failed[0]["step"]) + " (" + failed[0]["id"] + ") "
                             + ("timed out" if failed[0]["timed_out"] else "exited with " + str(failed[0]["exit_code"]))
                             + " on the bench host; its log is in the run's artifacts")
        if vm:
            self.update(job={"job_id": job["job_id"], "deadline_at": job["deadline_at"], "written": True})
            if inputs:
                self.write_inputs(alias, folder + "/" + bench.IN_FOLDER, inputs)
            # JOB.json last: it makes the folder a job for the VM agent, so a job is never seen without its signature.
            remote.write_file(alias, folder + "/SHEET.md", sheet_data)
            remote.write_file(alias, folder + "/" + bench.JOB_SIGNATURE, signature)
            remote.write_file(alias, folder + "/JOB.json", job_data)
            self.save("job.json", job)  # the job as written; job/ holds the copy of the job folder
        result = {"approved": True, "vm": vm, "job_id": job["job_id"], "steps_run": len(ran),
                  "reason": "Dispatched" + (": the VM job is written" if vm else ": no VM step")}
        self.update(stage="VM" if vm else "COLLECT", dispatch=result)
        self.notice("dispatch", "Bench batch dispatched: " + str(len(ran)) + " bench commands ran, "
                    + str(len(numbered(plan, "vm"))) + " VM steps" + (", " + str(len(inputs)) + " inputs" if inputs else ""),
                    stage="dispatch", status="vm" if vm else "no-vm")
        return result

    def approved_input(self, item: dict[str, Any]) -> bytes:
        """The content of an input, only while it is what the owner approved."""
        content = self.input_bytes(item["root"], item["path"])
        if hashlib.sha256(content).hexdigest() != item["sha256"]:
            raise ValueError("Input " + item["path"] + " changed since the owner approved the batch; start the batch again")
        return content

    def write_inputs(self, alias: str, folder: str, inputs: list[tuple[dict[str, Any], bytes]]) -> None:
        """Make in/ and write each input into it, read back and compared. in/ must not exist: what a before step put
        there would go to the VM agent as the factory's."""
        made = remote.run(alias, ["sh", "-c", 'umask 077; if [ -e "$1" ] || [ -L "$1" ]; then exit 4; fi; mkdir -- "$1"',
                                  "sh", folder], 60)
        if made["exit_code"] == 4:
            raise ValueError("A before step wrote {job}/in; in/ holds the batch's inputs")
        if made["exit_code"] != 0:
            raise remote.failure(made, "Making the folder of the inputs failed")
        for item, content in inputs:
            path = folder + "/" + item["name"]
            remote.write_file(alias, path, content, timeout=bench.INPUT_COPY_SECONDS)
            copy = remote.read_file(alias, path, len(content), timeout=bench.INPUT_COPY_SECONDS)
            if copy is None or hashlib.sha256(copy).hexdigest() != item["sha256"]:
                raise ValueError("Input " + item["path"] + ": the copy on the bench host does not match its hash")

    def run_steps(self, plan: dict[str, Any], phase: str, job_id: str | None) -> list[dict[str, Any]]:
        """Run the plan's command steps of one phase on the bench host, in order, and log each into the run's
        artifacts. {job} is the job folder of job_id, {checkout} the project's clone. The first failure stops the phase. Returns step, id, exit_code
        and timed_out of each."""
        policy = self.policy()
        commands = {c["id"]: c for c in policy["commands"]}
        alias = self.host(policy)
        gate = {"job": self.job_dir(job_id)} if job_id else {}
        if plan_uses(plan, policy, "checkout"):
            gate["checkout"] = "/".join(self.checkout())
        ran: list[dict[str, Any]] = []
        for n, step in numbered(plan, "command", phase):
            command = commands[step["id"]]
            if bench.uses(command, "job") and not job_id:
                raise ValueError("Step " + str(n) + " (" + step["id"] + ") uses {job} but the run has no job folder")
            argv = bench.expand(command, step.get("params", {}), gate)
            result = remote.run(alias, argv, command.get("timeout_seconds", 300))
            (self.artifacts / "commands").mkdir(parents=True, exist_ok=True)
            rcf.write_command_log(self.artifacts / "commands" / (str(n) + "-" + step["id"] + ".log"), argv,
                                  result["stdout"], result["stderr"])
            ran.append({"step": n, "id": step["id"], "exit_code": result["exit_code"], "timed_out": result["timed_out"]})
            self.update(**{"ran_" + phase: ran})
            if result["exit_code"] != 0:
                break
        return ran

    # -- VM job
    def bench_vm_check(self, data: dict[str, Any]) -> dict[str, Any]:
        """One status check of the VM job (bench.job_status). The job is expired when its deadline passed before it
        was done or failed. A bench host that does not answer counts as waiting until the deadline."""
        policy = self.policy()
        state = self.get()[1]
        job = state.get("job") or {}
        if not job.get("written"):
            raise ValueError("No VM job was written")
        now = self.clock()
        deadline = parse_time(job["deadline_at"])
        alias, folder = self.host(policy), self.job_dir(job["job_id"])
        if remote.run(alias, ["true"], PROBE_SECONDS)["exit_code"] != 0:
            status = {"state": "unreachable", "reason": "The bench host did not answer"}
        else:
            files: dict[str, bytes | None] = {}
            status = {}
            for name in bench.STATUS_FILES:
                try:
                    files[name] = remote.read_file(alias, folder + "/" + name, STATUS_LIMITS[name])
                except ValueError:
                    status = {"state": "failed", "reason": name + " of the job cannot be read (not a regular file, or too large)"}
                    break
            status = status or bench.job_status(files)
        if status["state"] in WAITING_STATES and now >= deadline:
            status = {"state": "expired", "reason": "The job did not end before its deadline"}
        waiting = status["state"] in WAITING_STATES
        next_at = max(now + timedelta(seconds=1), min(now + timedelta(seconds=bench.setting(policy, "poll_seconds")), deadline))
        checks = (state.get("vm") or {}).get("checks", 0) + 1
        record = {"state": status["state"], "reason": status["reason"], "checks": checks, "at": iso(now)}
        self.update(vm=record)
        self.save("vm-status.json", record)
        if status["state"] not in ("waiting", "unreachable"):
            self.notice("vm-" + status["state"], "Bench VM job " + status["state"] + " after " + str(checks) + " checks",
                        stage="vm", status=status["state"])
        return {"state": status["state"], "waiting": waiting, "next_at": iso(next_at), "reason": status["reason"]}

    def job_copied(self) -> bool:
        """Whether the files of this attempt's job folder are in the run's artifacts (the marker of fetch_job)."""
        return (self.artifacts / "job" / "fetched").exists()

    def fetch_job(self, job_id: str) -> list[str]:
        """Copy what exists of the job's files into the run's artifacts (job/), once."""
        target = self.artifacts / "job"
        if self.job_copied():
            return []
        shutil.rmtree(target, ignore_errors=True)  # a copy that did not complete
        staging = self.artifacts / "job-copy"
        shutil.rmtree(staging, ignore_errors=True)
        names = remote.fetch(self.host(), self.job_dir(job_id), JOB_FILES, staging, FETCH_MAX_BYTES, FETCH_SECONDS)
        target.mkdir(parents=True, exist_ok=True)
        for entry in staging.iterdir():
            if (target / entry.name).exists():
                raise ValueError("The run's artifacts already hold job/" + entry.name)
            entry.rename(target / entry.name)
        staging.rmdir()
        (target / "fetched").write_text(rcf.now() + "\n", encoding="utf-8")
        return names

    def run_after(self) -> list[dict[str, Any]]:
        """The after steps, once per run: collect runs them, finish only when collect did not."""
        state = self.get()[1]
        if state.get("after_started"):
            return state.get("ran_after") or []
        self.update(after_started=True)
        return self.run_steps(self.read("plan.json"), "after", (state.get("started") or {}).get("job_id"))

    def bench_collect(self, data: dict[str, Any]) -> dict[str, Any]:
        """Run the after steps, copy the job's files into the run's artifacts whenever the run has a job folder, and
        verify the outputs of a VM job (bench.verify_outputs). DONE only when every after step passed and the VM job
        (if any) is done with outputs that match RESULT.json and the job's expected names."""
        state = self.get()[1]
        if state.get("collect"):
            return state["collect"]
        if not (state.get("dispatch") or {}).get("approved"):
            raise ValueError("The batch was not dispatched")
        ran = self.run_after()
        failed = [r for r in ran if r["exit_code"] != 0]
        problems: list[str] = []
        job = state.get("job") or {}
        vm_state = (state.get("vm") or {}).get("state")
        if job.get("written") and (vm_state in WAITING_STATES or vm_state is None):
            vm_state = "expired"  # the wait loop ended without an end state of the job
        outputs = 0
        out = self.artifacts / "job" / "out"
        if state.get("job_folder"):
            self.fetch_job(state["started"]["job_id"])
            outputs = sum(1 for p in out.rglob("*") if p.is_file())
        if vm_state == "done":
            problems = bench.verify_outputs(self.artifacts / "job", self.read("job.json"))[:PROBLEMS_MAX]
        if failed:
            status = "FAILED"
            reason = ("Step " + str(failed[0]["step"]) + " (" + failed[0]["id"] + ") "
                      + ("timed out" if failed[0]["timed_out"] else "exited with " + str(failed[0]["exit_code"])))
        elif job.get("written") and vm_state == "expired":
            status, reason = "EXPIRED", "The VM job did not end before its deadline"
        elif job.get("written") and vm_state != "done":
            status, reason = "FAILED", "The VM job ended " + str(vm_state) + ": " + str((state.get("vm") or {}).get("reason"))
        elif problems:
            status, reason = "FAILED", "The outputs do not match RESULT.json or the job: " + str(len(problems)) + " problems"
        else:
            status, reason = "DONE", "Every step passed" + (" and every output matches RESULT.json" if job.get("written")
                                                            else "; the batch has no VM step, so no output was verified")
        result = {"status": status, "outputs": outputs, "reason": reason,
                  "folder": str(out if out.is_dir() else self.artifacts / "commands")}
        self.save("collect.json", {**result, "problems": problems, "after": ran})
        self.update(collect=result, stage="COLLECTED")
        self.notice("collect", "Bench batch collected: " + status + ", " + str(outputs) + " outputs",
                    stage="collect", status=status.lower())
        return result

    # -- end of run
    def bench_finish(self, data: dict[str, Any]) -> dict[str, Any]:
        """Runs after success and failure (trigger_rule all_done). On the bench host: the after steps when collect did
        not run them, CANCELLED when a VM job is not done, a copy of what exists, then the job folder goes and the lock
        is released (only while this run holds it). When the copy fails, the job folder stays and kept_job names it. In
        the checkout: the agents' read denials go. Every part is tried; then a failed part, or a failed node of the
        run, fails finish."""
        errors: list[str] = []
        done: list[str] = []
        kept_job = ""
        try:
            state = self.get()[1]
        except ValueError:
            state = {}
        started = state.get("started") or {}
        queue = state.get("queue") if isinstance(state.get("queue"), dict) else {}
        if (started or queue) and state.get("context"):
            policy = self.policy()
            steps: list[tuple[str, Callable[[], Any]]] = []
            if queue.get("ticket") and not queue.get("ticket_removed"):  # a failure, a cancel or a rejection in the queue
                steps.append(("ticket", lambda: remote.remove_file(self.host(policy), remote.queue_path(self.jobs(policy)), queue["ticket"])))
            if state.get("steps_started"):  # a before step may have run: the after steps clean up
                steps.append(("after steps", self.run_after))
            if state.get("job_folder"):
                steps.append(("job", lambda: self.end_job(state)))
            if started or queue.get("lock"):  # the queue check takes the lock before dispatch records the start
                steps.append(("lock", lambda: remote.release_lock(self.host(policy), self.jobs(policy), self.run_id)))
            for name, step in steps:
                try:
                    step()
                    done.append(name)
                except (ValueError, OSError) as exc:
                    errors.append(name + ": " + str(exc))
                    if name == "job" and not self.job_copied():
                        kept_job = started["job_id"]
        removed = [] if self.embedded else remove_denials(self.cwd)
        result = {"stage": state.get("stage"), "done": done, "errors": errors, "removed": removed, "kept_job": kept_job,
                  "failed_nodes": [str(n.get("node_id")) for n in rcf.failed_nodes()]}
        self.save("finish.json", result)
        if state.get("context"):
            self.update(finished=result)
        if errors:
            raise ValueError("Finish could not clean up on the bench host: " + "; ".join(errors)[:800]
                             + ". Check the jobs folder and the bench lock by hand" + kept_text([kept_job]))
        if not self.embedded:
            self.fail_for_failed_node([])
        return result

    def end_job(self, state: dict[str, Any]) -> None:
        """The only code that removes this run's own job folder: CANCELLED for a VM job that is not done, a copy of
        what exists, then the folder goes. A copy that fails raises before the folder goes, so no file is lost. A
        folder that is gone already (a resume, or removed by hand) needs nothing."""
        job_id = state["started"]["job_id"]
        cancel = bool((state.get("job") or {}).get("written")) and (state.get("collect") or {}).get("status") != "DONE"
        alias, folder = self.host(), self.job_dir(job_id)
        exists = remote.run(alias, ["sh", "-c", '[ -d "$1" ] && [ ! -L "$1" ]', "sh", folder], PROBE_SECONDS)
        if exists["exit_code"] == 1:
            return
        if exists["exit_code"] != 0:
            raise remote.failure(exists, "Looking for the job folder failed")
        if cancel:
            remote.write_file(alias, folder + "/CANCELLED", (rcf.now() + "\n").encode("utf-8"))
        self.fetch_job(job_id)
        removed = remote.run(alias, ["rm", "-rf", "--", folder], 300)
        if removed["exit_code"] != 0:
            raise remote.failure(removed, "Removing the job folder failed")

    def fail_for_failed_node(self, kept: list[str | None]) -> None:
        """Fails for the run's first failed node, and warns of the job folders that finish kept (job IDs)."""
        failed = rcf.failed_nodes()
        if failed:
            first = failed[0]
            raise ValueError("Node " + str(first.get("node_id")) + " failed: " + str(first.get("error", "no error text"))[:400]
                             + ". Fix the cause, then resume: " + rcf.continue_command("resume", self.run_id)
                             + ". Or end it: archon workflow abandon " + self.run_id + kept_text(kept))

    def bench_result(self, data: dict[str, Any]) -> dict[str, Any]:
        """The run's result from the run state: ok only for a collected batch with an analysis. Writes the analysis
        into the run's artifacts (analysis.json, report.md)."""
        try:
            state = self.get()[1]
        except ValueError:
            state = {}
        analysis = as_object(data.get("analysis"))
        if isinstance(analysis, dict):
            self.save("analysis.json", analysis)
            self.save("report.md", report_text(analysis))
        self.fail_for_failed_node([(state.get("finished") or {}).get("kept_job")])
        collect = state.get("collect") or {}
        if state.get("stage") == "STOPPED":
            status, reason = "STOPPED", "Stopped at the plan: " + str(state.get("stopped"))[:600]
        elif state.get("stage") == "REJECTED":
            status, reason = "REJECTED", "The owner rejected the batch"
        elif not collect:
            status, reason = "INCOMPLETE", "The batch was not collected"
        elif collect.get("status") != "DONE":
            status, reason = str(collect.get("status")), str(collect.get("reason"))
        elif not isinstance(analysis, dict):
            status, reason = "UNANALYSED", "The outputs were collected but not analysed"
        else:
            status, reason = "DONE", "Collected " + str(collect.get("outputs", 0)) + " outputs and analysed them"
        ok = status == "DONE"
        if state.get("context"):
            self.update(result={"ok": ok, "status": status})
        self.notice("result", "Bench batch " + ("done: " + str(collect.get("outputs", 0)) + " outputs analysed" if ok
                                                else "ended: " + status.lower()), stage="result", status=status.lower())
        return {"ok": ok, "status": status, "reason": reason, "report": str(self.artifacts / "report.md") if ok else "",
                **rcf.metric_output("rcf-bench", status, {})}


def report_text(analysis: dict[str, Any]) -> str:
    lines = ["# Bench analysis", "", str(analysis.get("summary", "")).strip(), ""]
    findings = [f for f in analysis.get("findings") or [] if isinstance(f, dict)]
    if findings:
        lines += ["## Findings", ""]
        for f in findings:
            evidence = ", ".join(str(e) for e in f.get("evidence") or [])
            lines.append("- [" + str(f.get("confidence", "?")) + "] " + str(f.get("statement", "")).strip()
                         + (" (" + evidence + ")" if evidence else ""))
        lines.append("")
    questions = [str(q) for q in analysis.get("open_questions") or []]
    if questions:
        lines += ["## Open questions", ""] + ["- " + q for q in questions] + [""]
    return "\n".join(lines)


def run_action(action: str, data: dict[str, Any]) -> dict[str, Any]:
    if action not in ACTIONS:
        raise ValueError("Unknown action: " + action)
    return getattr(BenchGates(), action)(data)
