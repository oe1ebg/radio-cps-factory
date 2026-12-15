"""Bench rules: the bench policy, the batch plan, the job files and the job outputs (docs/bench.md).

Pure functions on dicts, bytes and local folders. Nothing here connects to the bench host: .shared/remote.py does.

Plan format (what the plan agent writes, and what plan_problems checks):

    {
      "summary": "One paragraph for the owner: what the batch captures or finds out.",   (optional)
      "steps": [
        {"kind": "command", "id": "<bench command id>", "params": {"<name>": "<value>"}, "phase": "before"},
        {"kind": "vm", "text": "<what the VM agent does>", "outputs": ["<file name>", ...], "optional": ["<file name>"],
         "agent": "<agent id>", "program": "<vendor program>", "version": "<its version>", "model": "<radio model>",
         "inputs": ["<relative path of a file the step needs>"]},
        {"kind": "command", "id": "<bench command id>", "params": {}, "phase": "after"}
      ]
    }

- A command step names a command of the policy's bench.commands by id and gives a value for each of its params.
  {job} and {checkout} in a command's argv are reserved (RESERVED): the gate expands them to the run's job folder and
  to the project's clone on the bench host, which dispatch brings to the run's start commit before the first step. A
  policy does not declare a param with such a name and a plan does not set it.
  phase "before" runs at dispatch, before the VM agent starts; phase "after" runs at collect, after the job is done.
  Every "before" step comes before the first VM step and every "after" step after the last VM step.
- A VM step is plain text for the VM agent and the names of the files it delivers in out/. Names are flat:
  [A-Za-z0-9._-]+, not "." or "..", unique across the plan. "optional" names the outputs of the step that it makes
  only in some cases; they are not expected, and a step with outputs has at least one that is not optional.
  "program" is required: the vendor program the step drives, with its "version" and the radio "model", or "none" for a
  step that drives no vendor program (a build, a script, a command), then without version and model. "agent" is an id from the policy's agents; it may be left out when the policy has one agent. All VM steps of a plan name the same agent. A plan without a VM step is bench-host work only: no job goes to the VM agent.
  "inputs" are the files the step needs, each a path relative to the run's data folder (rcf-analyze) or to the
  repository. dispatch copies each to in/<last part of the path> in the job folder.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any

import remote

ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]*")
COMMAND_ID = re.compile(r"[a-z0-9][a-z0-9_-]*")
PARAM_NAME = re.compile(r"[a-z][a-z0-9_]*")
PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*)\}")  # {param}; other braces stay as they are
# The placeholders the gate fills, never params: what each one is on the bench host.
RESERVED = {"job": "the run's job folder", "checkout": "the project's clone at the run's start commit"}
OUTPUT_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")
JOB_ID = re.compile(r"[a-z0-9-]+")
SHA256 = re.compile(r"[0-9a-f]{64}")
SHELLS = {"sh", "bash", "zsh", "fish", "dash", "ksh", "cmd", "cmd.exe", "powershell", "pwsh"}

ENV_KEYS = ("host_env", "jobs_env", "checkouts_env", "vm_env", "libvirt_uri_env")  # each names a machine variable
BENCH_KEYS = {*ENV_KEYS, "commands", "max_steps", "wait_seconds",
              "poll_seconds", "lock_wait_seconds", "queue_wait_seconds", "agent_task", "agents", "agent_start_seconds", "vm_tools"}
COMMAND_KEYS = {"id", "argv", "params", "timeout_seconds"}
# (default, lowest, highest) of the whole-number settings.
LIMITS = {"max_steps": (20, 1, 100), "wait_seconds": (86400, 60, 604800), "poll_seconds": (300, 10, 3600),
          "lock_wait_seconds": (600, 0, 14400), "queue_wait_seconds": (86400, 60, 604800),
          "agent_start_seconds": (600, 60, 3600)}
# The name of the Windows scheduled task that starts the VM agent (docs/bench.md, "VM agent start"). The pattern also
# keeps a quote out of the PowerShell text the gate builds from it.
AGENT_TASK = re.compile(r"(?! )[A-Za-z0-9 ._-]{1,100}(?<! )")
# vm_tools: a repo-relative path of a WinGet configuration file. The characters keep a quote and a space out.
VM_TOOLS_PATH = re.compile(r"[A-Za-z0-9._/-]{1,200}")
# The bench host setting for vm_tools: the Windows folder in the VM that holds one <sha256>.applied file per applied
# tools file (docs/bench.md, "VM tools"). Fixed name, not named by the policy: it belongs to the machine.
VM_TOOLS_DIR_ENV = "FACTORY_BENCH_VM_TOOLS_DIR"
# A Windows folder as the helper and the gate accept it: a drive, then names. No quote, no space, no "..".
VM_TOOLS_DIR = re.compile(r"[A-Za-z]:\\(?:[A-Za-z0-9._-]+\\)*[A-Za-z0-9._-]+")
VM_TOOLS_HELPER = "tools/bench_vm_tools.py"
# The id of a VM agent in the policy's agents list (a VM step names it).
AGENT_ID = re.compile(r"[a-z][a-z0-9-]{0,19}")
AGENTS_MAX = 4
PATTERN_MAX = 200
PARAMS_MAX = 10
VALUE_MAX = 200
STEP_TEXT_MAX = 4000
VM_STEP_KEYS = ("kind", "text", "outputs", "optional", "agent", "program", "version", "model", "inputs")
# The input files of VM steps (docs/bench.md, "Inputs").
IN_FOLDER = "in"  # in the job folder; the gate's alone when the plan has inputs
INPUTS_MAX = 5  # different input paths of one plan
INPUT_PATH_MAX = 300
INPUT_MAX_BYTES = 10 * 1024 ** 2  # one file: the transfer holds it in memory
INPUTS_MAX_BYTES = 20 * 1024 ** 2  # all files of one plan
INPUT_COPY_SECONDS = 300  # one SSH transfer: each input is written once and read back once
WINDOWS_DEVICES = frozenset(["CON", "PRN", "AUX", "NUL"] + [port + str(n) for port in ("COM", "LPT") for n in range(1, 10)])
PROGRAM_NONE = "none"  # a VM step that drives no vendor program
FACT_MAX = 100  # program, version and model of a VM step
SUMMARY_MAX = 2000
RESULT_MAX_BYTES = 1024 * 1024
STATES = ("waiting", "claimed", "done", "failed", "cancelled")
STATUS_FILES = ("CLAIMED", "RESULTS.md", "FAILED", "CANCELLED")


def setting(bench: dict[str, Any], key: str) -> int:
    """A whole-number bench setting, or its default."""
    return bench.get(key, LIMITS[key][0])


def agents(bench: dict[str, Any]) -> list[dict[str, str]]:
    """The VM agents of a bench policy: its agents list. Empty: the policy names none (the owner starts the VM agent
    by hand)."""
    return list(bench.get("agents") or [])


def agent_task_problem(task: Any, label: str) -> str | None:
    if not isinstance(task, str) or not AGENT_TASK.fullmatch(task):
        return (label + " must be the name of a scheduled task: 1..100 characters of A-Z, a-z, 0-9, space, ., _ and -, "
                "not starting or ending with a space")
    return None


def placeholders(element: str) -> list[str]:
    return PLACEHOLDER.findall(element)


def uses(command: dict[str, Any], name: str) -> bool:
    """True when the argv of a bench command holds the placeholder {name}."""
    return any(name in placeholders(element) for element in command.get("argv", []))


def validate_bench(bench: Any) -> None:
    """The bench key of a policy. Raises ValueError with the first problem."""
    if not isinstance(bench, dict):
        raise ValueError("Policy bench must be an object")
    unknown = sorted(set(bench) - BENCH_KEYS)
    if unknown:
        raise ValueError("Unknown bench key: " + ", ".join(unknown) + ". Bench is {" + ", ".join(sorted(BENCH_KEYS)) + "}")
    for key in ENV_KEYS:
        if (key in ("host_env", "jobs_env") or key in bench) and (not isinstance(bench.get(key), str) or not ENV_NAME.fullmatch(bench[key])):
            raise ValueError("Policy bench " + key + " must name an environment variable (A-Z, 0-9, _)")
    for key, (_, low, high) in LIMITS.items():
        if key in bench and (type(bench[key]) is not int or not low <= bench[key] <= high):
            raise ValueError("Policy bench " + key + " must be a whole number, " + str(low) + ".." + str(high))
    if "agent_task" in bench:
        raise ValueError("Policy bench agent_task is no longer supported. Use agents: "
                         + json.dumps([{"id": "<id>", "task": bench["agent_task"]}])
                         + " (choose the id: the VM agent's setup and the jobs use it)")
    if "agents" in bench:
        listed = bench["agents"]
        if not isinstance(listed, list) or not 1 <= len(listed) <= AGENTS_MAX:
            raise ValueError("Policy bench agents must be a list of 1.." + str(AGENTS_MAX) + " agents {id, task}")
        if "vm_env" not in bench:
            raise ValueError("Policy bench agents needs vm_env: the tasks run in the VM")
        seen: set[str] = set()
        for agent in listed:
            if not isinstance(agent, dict) or set(agent) != {"id", "task"}:
                raise ValueError("Each bench agent is {id, task}")
            if not isinstance(agent["id"], str) or not AGENT_ID.fullmatch(agent["id"]):
                raise ValueError("Bench agent ids are a lowercase letter, then at most 19 lowercase letters, digits or -")
            if agent["id"] in seen:
                raise ValueError("Duplicate bench agent id: " + agent["id"])
            seen.add(agent["id"])
            problem = agent_task_problem(agent["task"], "Bench agent " + agent["id"] + " task")
            if problem:
                raise ValueError(problem)
    if "vm_tools" in bench:
        tools = bench["vm_tools"]
        if (not isinstance(tools, str) or not VM_TOOLS_PATH.fullmatch(tools) or tools.startswith("/")
                or any(part in ("", ".", "..") for part in tools.split("/"))):
            raise ValueError("Policy bench vm_tools must be a relative path in the repository (A-Z, a-z, 0-9, . _ - /), "
                             "without . or .. parts")
        if not agents(bench):
            raise ValueError("Policy bench vm_tools needs a VM agent (agents): the tools are for the VM")
    if setting(bench, "poll_seconds") > setting(bench, "wait_seconds"):
        raise ValueError("Policy bench poll_seconds must not be longer than wait_seconds")
    commands = bench.get("commands")
    if not isinstance(commands, list) or not commands:
        raise ValueError("Policy bench commands must be a non-empty list")
    ids: set[str] = set()
    for command in commands:
        validate_command(command, ids)
        if uses(command, "checkout") and "checkouts_env" not in bench:
            raise ValueError("Bench command " + command["id"] + " uses {checkout}: the policy's bench key needs checkouts_env, "
                             "the variable with the checkouts folder on the bench host")


def validate_command(command: Any, ids: set[str]) -> None:
    if not isinstance(command, dict) or set(command) - COMMAND_KEYS:
        raise ValueError("Each bench command is {id, argv, params, timeout_seconds}")
    cid = command.get("id")
    if not isinstance(cid, str) or not COMMAND_ID.fullmatch(cid):
        raise ValueError("Bench command ids are lowercase letters, digits, - or _")
    if cid in ids:
        raise ValueError("Duplicate bench command id: " + cid)
    ids.add(cid)
    argv = command.get("argv")
    if not isinstance(argv, list) or not argv or any(not isinstance(x, str) or not x for x in argv):
        raise ValueError("Bench command " + cid + ": argv must be a non-empty list of non-empty strings")
    if any("\0" in x or "\n" in x or "\r" in x for x in argv):
        raise ValueError("Bench command " + cid + ": argv must not hold NUL or line breaks")
    if Path(argv[0]).name.lower() in SHELLS:
        raise ValueError("Bench command " + cid + ": shell commands are not accepted; use direct argv")
    if placeholders(argv[0]):
        raise ValueError("Bench command " + cid + ": the executable must be fixed, not a {param}")
    params = command.get("params", {})
    if not isinstance(params, dict) or len(params) > PARAMS_MAX:
        raise ValueError("Bench command " + cid + ": params must be an object of at most " + str(PARAMS_MAX)
                         + " names and patterns")
    for name, pattern in params.items():
        if not PARAM_NAME.fullmatch(name):
            raise ValueError("Bench command " + cid + ": param names are lowercase words (a-z, 0-9, _)")
        if name in RESERVED:
            raise ValueError("Bench command " + cid + ": the param name " + name + " is reserved; {" + name + "} is "
                             + RESERVED[name])
        if not isinstance(pattern, str) or not pattern or len(pattern) > PATTERN_MAX:
            raise ValueError("Bench command " + cid + " param " + name + ": the pattern must be a regular expression of"
                             " 1.." + str(PATTERN_MAX) + " characters")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError("Bench command " + cid + " param " + name + ": invalid pattern: " + str(exc))
    used = {name for element in argv for name in placeholders(element)} - set(RESERVED)
    undeclared = sorted(used - set(params))
    if undeclared:
        raise ValueError("Bench command " + cid + " uses {" + "}, {".join(undeclared) + "} but params does not declare it")
    unused = sorted(set(params) - used)
    if unused:
        raise ValueError("Bench command " + cid + " declares params its argv does not use: " + ", ".join(unused))
    timeout = command.get("timeout_seconds", 300)
    if type(timeout) is not int or not 1 <= timeout <= 7200:
        raise ValueError("Bench command " + cid + ": timeout_seconds must be 1..7200")


def expand(command: dict[str, Any], params: dict[str, Any], gate: dict[str, str] | None = None) -> list[str]:
    """The argv of a bench command with every {param} replaced. Each value must match its pattern in full. A value is
    inserted once: a { in a value is never expanded again. gate holds the gate's values of the RESERVED placeholders;
    one without a value stays as written (the plan check and the owner's text). Raises ValueError."""
    declared = command.get("params", {})
    if not isinstance(params, dict):
        raise ValueError("Bench command " + str(command.get("id")) + ": params must be an object")
    missing = sorted(set(declared) - set(params))
    extra = sorted(set(params) - set(declared))
    if missing:
        raise ValueError("Bench command " + str(command.get("id")) + " needs params: " + ", ".join(missing))
    if extra:
        raise ValueError("Bench command " + str(command.get("id")) + " has no params named: " + ", ".join(extra))
    for name, value in params.items():
        if (not isinstance(value, str) or not value or len(value) > VALUE_MAX
                or any(c in value for c in "\0\n\r") or not re.fullmatch(declared[name], value)):
            # The value is not named: it came from an agent and may be anything.
            raise ValueError("Bench command " + str(command.get("id")) + " param " + name + ": the value does not match"
                             " its pattern " + declared[name])

    def put(match: re.Match[str]) -> str:
        if match.group(1) in RESERVED:
            return (gate or {}).get(match.group(1), match.group(0))
        if match.group(1) not in params:
            raise ValueError("Bench command " + str(command.get("id")) + ": unknown placeholder {" + match.group(1) + "}")
        return params[match.group(1)]
    return [PLACEHOLDER.sub(put, element) for element in command["argv"]]


def valid_output_name(name: Any) -> bool:
    return isinstance(name, str) and bool(OUTPUT_NAME.fullmatch(name)) and name not in (".", "..")


def valid_fact(value: Any) -> bool:
    """A program, version or model of a VM step: one line of 1..FACT_MAX characters."""
    return isinstance(value, str) and bool(value.strip()) and len(value) <= FACT_MAX and value.isprintable()


def program_problems(step: dict[str, Any], label: str) -> list[str]:
    """The program facts of a VM step. Messages name the field, never the value."""
    if "program" not in step:
        return [label + ": program is required: the vendor program's name, or " + PROGRAM_NONE
                + " when the step drives no vendor program"]
    if not valid_fact(step["program"]):
        return [label + ": program must be 1.." + str(FACT_MAX) + " characters without line breaks"]
    if step["program"] == PROGRAM_NONE:
        if "version" in step or "model" in step:
            return [label + ": a step with program " + PROGRAM_NONE + " names no version or model"]
        return []
    problems = []
    for field in ("version", "model"):
        if field not in step:
            problems.append(label + ": a step that drives a vendor program names its " + field)
        elif not valid_fact(step[field]):
            problems.append(label + ": " + field + " must be 1.." + str(FACT_MAX) + " characters without line breaks")
    return problems


def optional_problems(optional: Any, outputs: list[Any], label: str) -> list[str]:
    if not isinstance(optional, list) or any(not isinstance(name, str) for name in optional):
        return [label + ": optional must be a list of output names"]
    problems = []
    seen: set[str] = set()
    for name in optional:
        if name not in outputs:
            problems.append(label + ": optional output " + (name if valid_output_name(name) else "names")
                            + " is not one of the step's outputs")
        elif name in seen:
            problems.append(label + ": optional output " + name + " is named twice")
        seen.add(name)
    if outputs and all(name in optional for name in outputs):
        problems.append(label + ": every output is optional; name at least one required output (for example a note "
                        "of what the step found)")
    return problems


def input_name(path: str) -> str:
    """The name of an input in in/: the last part of its path."""
    return path.rsplit("/", 1)[-1]


def input_path_ok(path: Any) -> bool:
    """A relative path that stays inside its root, on one line."""
    return (isinstance(path, str) and 0 < len(path) <= INPUT_PATH_MAX and path.isprintable() and "\\" not in path
            and not any(part in ("", ".", "..") for part in path.split("/")))


def input_problems(inputs: Any, label: str) -> list[str]:
    """The inputs of one VM step. A message names a path only when the path rule holds for it."""
    if not isinstance(inputs, list):
        return [label + ": inputs must be a list of paths"]
    problems = []
    seen: set[str] = set()
    for k, path in enumerate(inputs, 1):
        if not input_path_ok(path):
            problems.append(label + ": input " + str(k) + " must be a relative path of 1.." + str(INPUT_PATH_MAX)
                            + " printable characters with / between its parts, without \\, empty, . or .. parts")
            continue
        name = input_name(path)
        if path in seen:
            problems.append(label + ": input " + path + " is named twice")
        elif not valid_output_name(name) or name.endswith(".") or name.split(".")[0].upper() in WINDOWS_DEVICES:
            problems.append(label + ": input " + path + ": the file name must be 1..100 characters of A-Z, a-z, 0-9, . _ -"
                            ", not ending in . and not a Windows device name")
        seen.add(path)
    return problems


def inputs_of(plan: dict[str, Any]) -> list[str]:
    """The different acceptable input paths of a plan's VM steps, in the order they are first named."""
    return list(dict.fromkeys(path for step in plan["steps"] if isinstance(step, dict) and step.get("kind") == "vm"
                              and isinstance(step.get("inputs"), list) for path in step["inputs"] if input_path_ok(path)))


def input_set_problems(paths: list[str]) -> list[str]:
    """The inputs of all VM steps together: how many files, and one name in in/ for each."""
    problems = []
    if len(paths) > INPUTS_MAX:
        problems.append("The plan names " + str(len(paths)) + " input files; at most " + str(INPUTS_MAX))
    names: dict[str, str] = {}
    for path in paths:
        other = names.setdefault(input_name(path).lower(), path)  # the share and Windows ignore case
        if other != path:
            problems.append("Inputs " + other + " and " + path + " would have the same name in in/")
    for name, path in names.items():
        other = names.get(remote.temporary_name(name).lower())
        if other:
            problems.append("The copy of input " + path + " to in/ would remove input " + other)
    return problems


def plan_problems(plan: Any, bench: dict[str, Any]) -> list[str]:
    """Every problem of a batch plan against the bench policy (docs/bench.md, rcf-bench step 3). Empty: the plan
    passes. Messages name step numbers, command ids and param names, never param values."""
    if not isinstance(plan, dict):
        return ["The plan must be an object {summary, steps}"]
    problems = []
    unknown = sorted(set(plan) - {"summary", "steps"})
    if unknown:
        problems.append("Unknown plan keys: " + ", ".join(unknown) + ". A plan is {summary, steps}")
    summary = plan.get("summary", "")
    if not isinstance(summary, str) or len(summary) > SUMMARY_MAX:
        problems.append("summary must be text of at most " + str(SUMMARY_MAX) + " characters")
    steps = plan.get("steps")
    if not isinstance(steps, list) or not steps:
        return problems + ["steps must be a non-empty list"]
    if len(steps) > setting(bench, "max_steps"):
        problems.append("The plan has " + str(len(steps)) + " steps; the policy allows " + str(setting(bench, "max_steps")))
    commands = {c["id"]: c for c in bench.get("commands", [])}
    vm_at = [i for i, s in enumerate(steps) if isinstance(s, dict) and s.get("kind") == "vm"]
    names: set[str] = set()
    ids = [a["id"] for a in agents(bench)]
    used: set[str] = set()
    for i, step in enumerate(steps):
        label = "Step " + str(i + 1)
        if not isinstance(step, dict):
            problems.append(label + " must be an object")
            continue
        kind = step.get("kind")
        if kind == "command":
            if set(step) - {"kind", "id", "params", "phase"}:
                problems.append(label + ": a command step is {kind, id, params, phase}")
            cid = step.get("id")
            if not isinstance(cid, str) or cid not in commands:
                problems.append(label + ": no bench command has this id; use one of: " + ", ".join(sorted(commands)))
            else:
                try:
                    expand(commands[cid], step.get("params", {}))
                except ValueError as exc:
                    problems.append(label + ": " + str(exc))
            phase = step.get("phase")
            if phase not in ("before", "after"):
                problems.append(label + ": phase must be before or after")
            elif vm_at and phase == "before" and i > vm_at[0]:
                problems.append(label + ": a before step must come before the first VM step")
            elif vm_at and phase == "after" and i < vm_at[-1]:
                problems.append(label + ": an after step must come after the last VM step")
        elif kind == "vm":
            if set(step) - set(VM_STEP_KEYS):
                problems.append(label + ": a VM step is {" + ", ".join(VM_STEP_KEYS) + "}")
            agent = step.get("agent")
            if "agent" in step and (not isinstance(agent, str) or agent not in ids):
                problems.append(label + ": agent must be one of: " + (", ".join(ids) or "none (the policy names no agent)"))
            elif agent is None and len(ids) > 1:
                problems.append(label + ": the policy has several agents; the step must name one of: " + ", ".join(ids))
            else:
                used.add(agent if agent is not None else (ids[0] if ids else ""))
            text = step.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > STEP_TEXT_MAX or "\0" in text:
                problems.append(label + ": text must be non-empty text of at most " + str(STEP_TEXT_MAX) + " characters")
            problems += program_problems(step, label)
            if "inputs" in step:
                problems += input_problems(step["inputs"], label)
            outputs = step.get("outputs", [])
            if not isinstance(outputs, list):
                problems.append(label + ": outputs must be a list of file names")
                continue
            for name in outputs:
                if not valid_output_name(name):
                    problems.append(label + ": output names are 1..100 characters of A-Z, a-z, 0-9, . _ -")
                elif name in names:
                    problems.append(label + ": output " + name + " is named twice")
                else:
                    names.add(name)
            if "optional" in step:
                problems += optional_problems(step["optional"], outputs, label)
        else:
            problems.append(label + ": kind must be command or vm")
    problems += input_set_problems(inputs_of(plan))
    if len(used) > 1:
        problems.append("The VM steps name several agents (" + ", ".join(sorted(used)) + "); one batch is one job for "
                        "one agent. Use one agent for every VM step")
    return problems


def plan_agent(plan: dict[str, Any], bench: dict[str, Any]) -> str | None:
    """The id of the agent the batch's VM steps are for: the one the steps name, or the only agent of the policy.
    None: the policy names no agent. The plan must have passed plan_problems."""
    ids = [a["id"] for a in agents(bench)]
    named = {s["agent"] for s in plan["steps"] if s.get("kind") == "vm" and "agent" in s}
    if named:
        return sorted(named)[0]
    return ids[0] if ids else None


def job_step(n: int, step: dict[str, Any]) -> dict[str, Any]:
    """A VM step of a checked plan as JOB.json holds it: version and model only with a program, optional and inputs
    only when they name a file. An input is named as in in/, never by its path."""
    entry: dict[str, Any] = {"n": n, "text": step["text"], "outputs": list(step.get("outputs", [])),
                             "program": step["program"]}
    entry.update({field: step[field] for field in ("version", "model") if field in step})
    if step.get("optional"):
        entry["optional"] = list(step["optional"])
    if step.get("inputs"):
        entry["inputs"] = [input_name(path) for path in step["inputs"]]
    return entry


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def job_document(run_id: str, n: int, plan: dict[str, Any], approved_by: str, now: datetime,
                 wait_seconds: int, agent: str | None = None,
                 inputs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """JOB.json of the n-th job of a run. Only the VM steps go to the VM agent; command steps stay with the gate.
    agent is the id of the VM agent the job is for (plan_agent); None: the job names none.
    inputs are the plan gate's records of the input files; their names, hashes and sizes are under the signature.
    The plan must have passed plan_problems."""
    if agent is not None and (not isinstance(agent, str) or not AGENT_ID.fullmatch(agent)):
        raise ValueError("The agent must be an agent id")
    if not isinstance(run_id, str) or len(run_id) < 8 or not JOB_ID.fullmatch(run_id[:8].lower()):
        raise ValueError("The run ID must start with 8 letters, digits or -")
    if type(n) is not int or n < 1:
        raise ValueError("The job number must be a whole number from 1")
    if not isinstance(approved_by, str) or not approved_by.strip():
        raise ValueError("A job needs the name of who approved it")
    if now.tzinfo is None:
        raise ValueError("now must carry a time zone")
    if type(wait_seconds) is not int or wait_seconds < 1:
        raise ValueError("wait_seconds must be a whole number of seconds, at least 1")
    vm_steps = [s for s in plan["steps"] if s["kind"] == "vm"]
    steps = [job_step(i + 1, s) for i, s in enumerate(vm_steps)]
    stamp = iso(now)
    job = {"schema_version": 1, "job_id": run_id[:8].lower() + "-" + str(n), "run_id": run_id, "created_at": stamp,
           "approved": True, "approved_by": approved_by.strip(), "approved_at": stamp, "steps": steps,
           "expected": [name for s in steps for name in s["outputs"] if name not in s.get("optional", [])],
           "deadline_at": iso(now + timedelta(seconds=wait_seconds))}
    if agent is not None:
        job["agent"] = agent
    if inputs:
        job["inputs"] = [{key: record[key] for key in ("name", "sha256", "bytes")} for record in inputs]
    return job


# The VM agent's local work folder for one job (docs/bench-agent.md, "Work folder"). The share that holds the jobs
# folder cannot resolve real paths in Windows, so builds and scripts never run there.
WORK_ROOT = "C:\\work"


def work_folder(job_id: str) -> str:
    return WORK_ROOT + "\\" + job_id


def sheet_text(job: dict[str, Any]) -> str:
    """SHEET.md: the steps of a job in plain text for the VM agent."""
    lines = ["# Job " + job["job_id"], "",
             "Approved in Archon by " + job["approved_by"] + " at " + job["approved_at"] + ". Do not ask again.",
             "Deadline: " + job["deadline_at"] + ". After the deadline, or when CANCELLED exists, stop.", ""]
    if job.get("agent"):
        lines += ["This job is for the agent " + job["agent"] + ". Any other agent leaves it alone.", ""]
    lines += ["## Work folder", "",
              "Never build or run project code in the job folder on the share: the share cannot resolve real paths.",
              "Copy what a step needs (for example src) to " + work_folder(job["job_id"]) + " (robocopy /MIR; an exit code "
              "below 8 is success), run the step there, and copy its outputs into out/. Remove "
              + work_folder(job["job_id"]) + " at the end, also after a failure.", ""]
    if job.get("inputs"):
        local = WORK_ROOT + "\\signed\\<your id>\\" + job["job_id"] + "\\" + IN_FOLDER
        lines += ["## Inputs", "",
                  "Before the first step, copy each file below from in/ in the job folder to " + local + ". Check the "
                  "SHA-256 and the size of each copy. From then on use only these copies, also where a step says "
                  "in/<name>; when a program changes one, work on a further copy in your work folder. A missing file or "
                  "a mismatch: write FAILED and name the input. Never write in in/. Remove " + local + " at the end, also "
                  "after a failure.", ""]
        lines += ["- " + item["name"] + ": sha256 " + item["sha256"] + ", " + str(item["bytes"]) + " bytes"
                  for item in job["inputs"]] + [""]
    lines += ["## Steps", ""]
    for step in job["steps"]:
        lines.append(str(step["n"]) + ". " + step["text"].strip())
        if step["program"] == PROGRAM_NONE:
            lines.append("   Program: none. This step drives no vendor program. If it needs one, it is unclear: write "
                         "FAILED.")
        else:
            lines.append("   Program: " + step["program"] + ", version " + step["version"] + ", radio model "
                         + step["model"] + ". Use this program and version. If the installed version is another one, "
                         "do not go on: write FAILED and name both versions.")
        if step.get("inputs"):
            lines.append("   Inputs in in/: " + ", ".join(step["inputs"]))
        if step["outputs"]:
            lines.append("   Outputs in out/: " + ", ".join(step["outputs"]))
        if step.get("optional"):
            lines.append("   Optional: " + ", ".join(step["optional"]) + ". Deliver each only when the step makes it. "
                         "Never put an empty or placeholder file in its place.")
        lines.append("")
    lines += ["## When you finish", "",
              "- Every expected output is in out/: " + (", ".join(job["expected"]) or "none") + ".",
              "- RESULT.json lists every file in out/ with its sha256 and bytes.",
              "- RESULTS.md says what you did; its last line is DONE.",
              "- If you cannot do the job, write FAILED (one paragraph, why) instead.", ""]
    return "\n".join(lines)


# Job signing (docs/bench.md, "Job signing key"). The gate signs the bytes of JOB.json followed directly by the bytes of
# SHEET.md with one SSH key; the signature is JOB.sig. The VM agent verifies the same bytes with Windows ssh-keygen
# before it acts (docs/bench-agent.md, "Check the job"). The private key's path is a machine setting: fixed name, never
# named by the policy.
JOB_KEY_ENV = "FACTORY_BENCH_JOB_KEY"
JOB_NAMESPACE = "rcf-bench-job"
JOB_SIGNATURE = "JOB.sig"


def job_bytes(job: dict[str, Any]) -> bytes:
    return (json.dumps(job, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def job_status(files: dict[str, bytes | None]) -> dict[str, str]:
    """The state of a job from the contents of CLAIMED, RESULTS.md, FAILED and CANCELLED (None or missing: the file
    is absent). The reason names files and rules, never their content."""
    unknown = sorted(set(files) - set(STATUS_FILES))
    if unknown:
        raise ValueError("job_status reads only " + ", ".join(STATUS_FILES) + "; not " + ", ".join(unknown))
    present = {name for name in STATUS_FILES if files.get(name) is not None}
    if "CANCELLED" in present:
        return {"state": "cancelled", "reason": "CANCELLED exists: the run stopped waiting for this job"}
    if "FAILED" in present:
        return {"state": "failed", "reason": "The VM agent wrote FAILED"}
    if "RESULTS.md" in present:
        try:
            text = files["RESULTS.md"].decode("utf-8-sig")  # type: ignore[union-attr]  # a leading BOM from Windows
        except UnicodeDecodeError:
            return {"state": "failed", "reason": "RESULTS.md is not UTF-8 text"}
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if lines and lines[-1] == "DONE":
            if "CLAIMED" not in present:
                return {"state": "failed", "reason": "RESULTS.md ends with DONE but CLAIMED is missing"}
            return {"state": "done", "reason": "RESULTS.md ends with DONE"}
        return {"state": "claimed" if "CLAIMED" in present else "waiting",
                "reason": "RESULTS.md does not end with DONE yet"}
    if "CLAIMED" in present:
        return {"state": "claimed", "reason": "The VM agent claimed the job"}
    return {"state": "waiting", "reason": "No VM agent has claimed the job yet"}


def vm_tools_dir(value: Any) -> str:
    """The VM tools folder from the bench host setting. ValueError when it is not a plain Windows folder."""
    text = value.strip().rstrip("\\") if isinstance(value, str) else ""
    if not VM_TOOLS_DIR.fullmatch(text) or any(part in (".", "..") for part in text.split("\\")):
        raise ValueError(VM_TOOLS_DIR_ENV + " must be a Windows folder such as C:\\BenchTools\\applied "
                         "(letters, digits, . _ - only, no spaces)")
    return text


def fingerprint_name(sha: str) -> str:
    """The name of the file that records an applied tools file: <sha256>.applied, lowercase hex."""
    if not isinstance(sha, str) or not SHA256.fullmatch(sha):
        raise ValueError("A fingerprint needs a lowercase SHA256")
    return sha + ".applied"


def vm_tools_file(repo: Path, relative: str) -> Path:
    """The policy's vm_tools file in the checkout, a regular file that stays inside it. ValueError otherwise."""
    root = repo.resolve()
    path = root / relative
    if path.is_symlink() or not path.is_file() or root not in path.resolve().parents:
        raise ValueError("The vm_tools file " + relative + " is not a regular file in the checkout")
    return path


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_outputs(local_dir: Path, job: dict[str, Any]) -> list[str]:
    """Every problem of a copied job folder (RESULT.json and out/) against its job. Empty: the outputs are complete
    and every name, hash and size matches. Only the names in expected must be in out/: a step's optional output may be
    absent."""
    result_path = Path(local_dir) / "RESULT.json"
    if not result_path.is_file() or result_path.is_symlink():
        return ["RESULT.json is missing"]
    if result_path.stat().st_size > RESULT_MAX_BYTES:
        return ["RESULT.json is larger than " + str(RESULT_MAX_BYTES) + " bytes"]
    try:
        # utf-8-sig: Windows PowerShell 5.1 writes UTF-8 with a byte order mark; one leading BOM is accepted.
        result = json.loads(result_path.read_text(encoding="utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        return ["RESULT.json is not valid JSON"]
    if not isinstance(result, dict) or set(result) - {"schema_version", "job_id", "files", "notes"}:
        return ["RESULT.json must be {schema_version, job_id, files, notes}"]
    problems = []
    if result.get("schema_version") != 1:
        problems.append("RESULT.json schema_version must be 1")
    if result.get("job_id") != job["job_id"]:
        problems.append("RESULT.json names another job")
    if not isinstance(result.get("notes", ""), str):
        problems.append("RESULT.json notes must be text")
    entries = result.get("files")
    if not isinstance(entries, list):
        return problems + ["RESULT.json files must be a list"]
    listed: dict[str, dict[str, Any]] = {}
    for i, entry in enumerate(entries):
        label = "RESULT.json file " + str(i + 1)
        if not isinstance(entry, dict) or set(entry) != {"name", "sha256", "bytes"}:
            problems.append(label + " must be {name, sha256, bytes}")
        elif not valid_output_name(entry["name"]):
            problems.append(label + ": the name is not a valid output name")
        elif entry["name"] in listed:
            problems.append(label + ": " + entry["name"] + " is listed twice")
        elif not isinstance(entry["sha256"], str) or not SHA256.fullmatch(entry["sha256"]):
            problems.append(label + ": sha256 must be 64 lowercase hex digits")
        elif type(entry["bytes"]) is not int or entry["bytes"] < 0:
            problems.append(label + ": bytes must be a whole number")
        else:
            listed[entry["name"]] = entry
    out = Path(local_dir) / "out"
    found: dict[str, Path] = {}
    if out.is_symlink() or (out.exists() and not out.is_dir()):
        problems.append("out is not a folder")
    elif out.is_dir():
        for path in sorted(out.iterdir()):
            if path.is_symlink() or not path.is_file():
                problems.append("out/" + path.name + " is not a regular file")
            elif not valid_output_name(path.name):
                problems.append("out/ holds a file with an invalid name")
            else:
                found[path.name] = path
    for name in sorted(set(found) - set(listed)):
        problems.append("out/" + name + " is not listed in RESULT.json")
    for name in sorted(set(listed) - set(found)):
        problems.append(name + " is listed in RESULT.json but not in out/")
    for name in sorted(set(found) & set(listed)):
        size = found[name].stat().st_size
        if size != listed[name]["bytes"]:
            problems.append("out/" + name + " has " + str(size) + " bytes; RESULT.json says " + str(listed[name]["bytes"]))
        elif file_sha256(found[name]) != listed[name]["sha256"]:
            problems.append("out/" + name + " does not match its sha256 in RESULT.json")
    for name in job.get("expected", []):
        if name not in found:
            problems.append("Expected output " + name + " is missing")
    return problems
