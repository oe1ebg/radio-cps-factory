"""Bench rules (docs/bench.md): the bench policy, the batch plan, the job files and the job outputs. No network."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SHARED = Path(__file__).resolve().parents[1] / ".shared"
sys.path.insert(0, str(SHARED))
spec = importlib.util.spec_from_file_location("bench", SHARED / "bench.py")
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)
rcf_spec = importlib.util.spec_from_file_location("rcf_for_bench", SHARED / "rcf.py")
rcf = importlib.util.module_from_spec(rcf_spec)
rcf_spec.loader.exec_module(rcf)
import remote  # noqa: E402

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
RUN_ID = "abcdef0123456789"


def policy_bench(**overrides):
    base = {"host_env": "FACTORY_BENCH_HOST", "jobs_env": "FACTORY_BENCH_JOBS", "vm_env": "FACTORY_BENCH_VM",
            "commands": [
                {"id": "capture-start", "argv": ["/srv/tools/capture", "start", "--name", "{name}"],
                 "params": {"name": "^[a-z0-9-]{1,40}$"}, "timeout_seconds": 60},
                {"id": "capture-stop", "argv": ["/srv/tools/capture", "stop"], "timeout_seconds": 60},
                {"id": "label", "argv": ["/srv/tools/label", "--file={name}.bin"], "params": {"name": "[a-z]+"}}],
            "max_steps": 5, "wait_seconds": 3600, "poll_seconds": 60, "lock_wait_seconds": 600}
    base.update(overrides)
    return base


def plan(**overrides):
    base = {"summary": "Capture one read.",
            "steps": [{"kind": "command", "id": "capture-start", "params": {"name": "read-1"}, "phase": "before"},
                      {"kind": "vm", "program": "Example CPS", "version": "1.0", "model": "Example-1",
                       "text": "Read the radio in the vendor software.", "outputs": ["read-1.img"]},
                      {"kind": "vm", "program": "none", "text": "Save the log.", "outputs": ["read-1.log"]},
                      {"kind": "command", "id": "capture-stop", "params": {}, "phase": "after"}]}
    base.update(overrides)
    return base


def optional_plan():
    """plan() with an optional output in its second VM step."""
    steps = deepcopy(plan()["steps"])
    steps[2].update(outputs=["read-1.log", "zones-1.csv"], optional=["zones-1.csv"])
    return plan(steps=steps)


class ValidateBenchTests(unittest.TestCase):
    def refused(self, value, text):
        with self.assertRaises(ValueError) as caught:
            bench.validate_bench(value)
        self.assertIn(text, str(caught.exception))

    def test_valid_bench_passes(self):
        bench.validate_bench(policy_bench())
        minimal = {"host_env": "H", "jobs_env": "J", "commands": [{"id": "x", "argv": ["/bin/true"]}]}
        bench.validate_bench(minimal)

    def test_agents(self):
        two = [{"id": "cli", "task": "Bench CLI"}, {"id": "gui", "task": "Bench GUI"}]
        bench.validate_bench(policy_bench(agents=two))
        bench.validate_bench(policy_bench(agents=two[:1]))
        bench.validate_bench(policy_bench(agents=[{"id": "a" + str(n), "task": "t" + str(n)} for n in range(4)]))
        bench.validate_bench(policy_bench(agents=[{"id": "a" + "b-1" * 6 + "c", "task": "t"}]))  # 20 characters
        self.assertEqual(bench.agents(policy_bench(agents=two)), two)
        self.assertEqual(bench.agents(policy_bench()), [])

    def test_vm_tools(self):
        bench.validate_bench(policy_bench(agents=[{"id": "cli", "task": "Bench Agent"}], vm_tools="tools/vm.winget.yaml"))
        bench.validate_bench(policy_bench(agents=[{"id": "cli", "task": "t"}], vm_tools="vm.yaml"))

    def test_vm_tools_refused(self):
        ok = {"agents": [{"id": "cli", "task": "Bench Agent"}]}
        self.refused(policy_bench(vm_tools="tools/vm.yaml"), "vm_tools needs a VM agent")
        for bad in ("/tools/vm.yaml", "../vm.yaml", "tools/../vm.yaml", "tools//vm.yaml", "./vm.yaml", "tools/", "", "a b.yaml",
                    "tools\\vm.yaml", "vm'.yaml", 5, None, ["vm.yaml"]):
            self.refused(policy_bench(vm_tools=bad, **ok), "vm_tools must be a relative path")

    def test_vm_tools_helpers(self):
        self.assertEqual(bench.vm_tools_dir(" C:\\BenchTools\\applied\\ "), "C:\\BenchTools\\applied")
        for bad in ("", "applied", "C:\\a b", "C:\\..", "C:\\a\\..\\b", "C:\\a'b", 'C:\\a"b', "C:\\", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                bench.vm_tools_dir(bad)
        self.assertEqual(bench.fingerprint_name("a" * 64), "a" * 64 + ".applied")
        for bad in ("A" * 64, "a" * 63, "", None):
            with self.assertRaises(ValueError):
                bench.fingerprint_name(bad)

    def test_agent_task_is_refused_with_its_replacement(self):
        with self.assertRaises(ValueError) as caught:
            bench.validate_bench(policy_bench(agent_task="Bench Agent"))
        self.assertIn('Use agents: [{"id": "<id>", "task": "Bench Agent"}]', str(caught.exception))
        self.refused(policy_bench(agent_task="Bench Agent", agents=[{"id": "cli", "task": "t"}]), "agent_task is no longer supported")
        self.refused(policy_bench(agent_task=5), "agent_task is no longer supported")

    def test_agents_refused(self):
        task = {"id": "cli", "task": "Bench CLI"}
        self.refused(policy_bench(agents=[]), "agents must be a list of 1..4")
        self.refused(policy_bench(agents="cli"), "agents must be a list of 1..4")
        self.refused(policy_bench(agents=[{"id": "a" + str(n), "task": "t"} for n in range(5)]), "agents must be a list of 1..4")
        self.refused(policy_bench(agents=[task, dict(task, task="Other")]), "Duplicate bench agent id: cli")
        for bad in ("", "Cli", "1a", "-a", "a_b", "a b", "a" * 21, None, 3):
            self.refused(policy_bench(agents=[dict(task, id=bad)]), "agent ids")
        for bad in ("", " a", "a ", "it's", 'a"b', "a" * 101, None, 3):
            self.refused(policy_bench(agents=[dict(task, task=bad)]), "Bench agent cli task")
        self.refused(policy_bench(agents=[{"id": "cli"}]), "{id, task}")
        self.refused(policy_bench(agents=[dict(task, extra=1)]), "{id, task}")
        self.refused(policy_bench(agents=["cli"]), "{id, task}")
        value = policy_bench(agents=[task])
        del value["vm_env"]
        self.refused(value, "agents needs vm_env")

    def test_shape_refused(self):
        self.refused([], "must be an object")
        self.refused(policy_bench(extra=1), "Unknown bench key: extra")

    def test_env_names(self):
        for key in ("host_env", "jobs_env"):
            value = policy_bench()
            del value[key]
            self.refused(value, "bench " + key)
        self.refused(policy_bench(host_env="bench.example.invalid"), "bench host_env")
        self.refused(policy_bench(vm_env=""), "bench vm_env")

    def test_limits(self):
        self.refused(policy_bench(max_steps=0), "max_steps")
        self.refused(policy_bench(max_steps=True), "max_steps")
        self.refused(policy_bench(wait_seconds="3600"), "wait_seconds")
        self.refused(policy_bench(poll_seconds=5), "poll_seconds")
        self.refused(policy_bench(lock_wait_seconds=14401), "lock_wait_seconds")
        for bad in (59, 604801, 0, -1, True, "86400", 86400.0, None):
            self.refused(policy_bench(queue_wait_seconds=bad), "queue_wait_seconds must be a whole number, 60..604800")
        for good in (60, 86400, 604800):
            bench.validate_bench(policy_bench(queue_wait_seconds=good))
        self.assertEqual(bench.setting(policy_bench(), "queue_wait_seconds"), 86400)
        self.refused(policy_bench(wait_seconds=120, poll_seconds=300), "poll_seconds must not be longer")

    def test_commands_refused(self):
        def with_command(**fields):
            command = {"id": "x", "argv": ["/srv/tools/x"]}
            command.update(fields)
            return policy_bench(commands=[command])
        self.refused(policy_bench(commands=[]), "non-empty list")
        self.refused(with_command(extra=1), "Each bench command is")
        self.refused(with_command(id="Bad Id"), "ids are lowercase")
        self.refused(policy_bench(commands=[{"id": "x", "argv": ["a"]}, {"id": "x", "argv": ["b"]}]), "Duplicate")
        self.refused(with_command(argv=[]), "argv must be")
        self.refused(with_command(argv=["a", ""]), "argv must be")
        self.refused(with_command(argv=["a", "b\nc"]), "NUL or line breaks")
        self.refused(with_command(argv=["/bin/sh", "-c", "x"]), "shell commands")
        self.refused(with_command(argv=["{tool}"], params={"tool": "[a-z]+"}), "executable must be fixed")
        self.refused(with_command(argv=["a", "{n}"], params={"N": "x"}), "param names")
        self.refused(with_command(argv=["a", "{n}"], params={"n": "("}), "invalid pattern")
        self.refused(with_command(argv=["a", "{n}"], params={"n": "x" * 201}), "pattern must be")
        self.refused(with_command(argv=["a", "{n}"]), "params does not declare it")
        self.refused(with_command(argv=["a"], params={"n": "x"}), "does not use: n")
        self.refused(with_command(timeout_seconds=0), "timeout_seconds")
        self.refused(with_command(timeout_seconds=7201), "timeout_seconds")

    def test_job_is_a_reserved_placeholder(self):
        def with_command(**fields):
            return policy_bench(commands=[{"id": "x", "argv": ["/srv/tools/x"], **fields}])
        # {job} needs no param and may sit in any argument but the executable.
        bench.validate_bench(with_command(argv=["/srv/tools/x", "{job}/src"]))
        bench.validate_bench(with_command(argv=["/srv/tools/x", "{job}/{name}"], params={"name": "[a-z]+"}))
        # A policy that declares a param named job is refused, used or not.
        for argv in (["/srv/tools/x", "{job}"], ["/srv/tools/x", "a"]):
            with self.assertRaisesRegex(ValueError, "param name job is reserved"):
                bench.validate_bench(with_command(argv=argv, params={"job": "[a-z]+"}))
        self.refused(with_command(argv=["{job}/tool"]), "executable must be fixed")

    def test_checkout_is_a_reserved_placeholder_that_needs_checkouts_env(self):
        def with_command(**fields):
            return policy_bench(checkouts_env="FACTORY_BENCH_CHECKOUTS", commands=[{"id": "x", **fields}])
        good = with_command(argv=["git", "-C", "{checkout}", "status"])
        bench.validate_bench(good)
        self.refused(with_command(argv=["git", "{checkout}"], params={"checkout": ".*"}), "param name checkout is reserved")
        self.refused({**good, "checkouts_env": "/srv/checkouts"}, "bench checkouts_env must name")
        del good["checkouts_env"]
        self.refused(good, "Bench command x uses {checkout}: the policy's bench key needs checkouts_env")

    def test_other_braces_are_literal(self):
        bench.validate_bench(policy_bench(commands=[{"id": "x", "argv": ["/srv/tools/x", "{}", "{Upper}"]}]))


class PolicyTests(unittest.TestCase):
    """The policy check of rcf.py takes the bench key and the bench keys of a radio."""

    def policy(self, **overrides):
        base = {"schema_version": 1, "checks": [{"id": "unit", "argv": ["python3", "-m", "unittest"]}],
                "oracle_checks": [{"id": "conformance", "argv": ["python3", "conformance.py"]}],
                "qa_allowed_executables": ["python3"]}
        base.update(overrides)
        return base

    def radio(self, **overrides):
        base = {"port_env": "PROJECT_RADIO_PORT", "setup": "Connect the radio.",
                "checks": [{"id": "radio-read", "argv": ["tool", "read", "{port}"]}]}
        base.update(overrides)
        return base

    def test_bench_key_accepted_and_checked(self):
        rcf.validate_policy(self.policy(bench=policy_bench()))
        with self.assertRaisesRegex(ValueError, "bench commands"):
            rcf.validate_policy(self.policy(bench=policy_bench(commands=[])))

    def test_remote_radio_keys(self):
        rcf.validate_policy(self.policy(bench=policy_bench(), radio=self.radio(host_env="FACTORY_BENCH_HOST",
                                                         checkouts_env="FACTORY_BENCH_CHECKOUTS")))
        with self.assertRaisesRegex(ValueError, "both host_env and checkouts_env"):
            rcf.validate_policy(self.policy(bench=policy_bench(), radio=self.radio(host_env="FACTORY_BENCH_HOST")))
        with self.assertRaisesRegex(ValueError, "both host_env and checkouts_env"):
            rcf.validate_policy(self.policy(bench=policy_bench(), radio=self.radio(checkouts_env="FACTORY_BENCH_CHECKOUTS")))
        with self.assertRaisesRegex(ValueError, "host_env must name"):
            rcf.validate_policy(self.policy(bench=policy_bench(), radio=self.radio(host_env="bench", checkouts_env="FACTORY_BENCH_CHECKOUTS")))
        with self.assertRaisesRegex(ValueError, "Each radio is"):
            rcf.validate_policy(self.policy(bench=policy_bench(), radio=self.radio(host="FACTORY_BENCH_HOST")))
        with self.assertRaisesRegex(ValueError, "needs the policy's bench key"):
            rcf.validate_policy(self.policy(radio=self.radio(host_env="FACTORY_BENCH_HOST",
                                                             checkouts_env="FACTORY_BENCH_CHECKOUTS")))

    def test_bench_variables_are_secrets(self):
        policy = self.policy(bench=policy_bench(), radios=[{"id": "a", **self.radio(
            host_env="FACTORY_RADIO_HOST", checkouts_env="FACTORY_BENCH_CHECKOUTS")}])
        env = rcf.secrets_for(policy).env
        for name in ("FACTORY_BENCH_HOST", "FACTORY_BENCH_JOBS", "FACTORY_BENCH_VM", "FACTORY_RADIO_HOST",
                     "FACTORY_BENCH_CHECKOUTS"):
            self.assertIn(name, env)
        alone = self.policy(bench=policy_bench(checkouts_env="FACTORY_BENCH_CHECKOUTS"))  # without a radio that names it
        self.assertIn("FACTORY_BENCH_CHECKOUTS", rcf.secrets_for(alone).env)
        without_vm = {k: v for k, v in policy_bench().items() if k != "vm_env"}
        self.assertNotIn("FACTORY_BENCH_VM", rcf.secrets_for(self.policy(bench=without_vm)).env)


class ExpandTests(unittest.TestCase):
    def setUp(self):
        self.commands = {c["id"]: c for c in policy_bench()["commands"]}

    def test_whole_and_inner_element(self):
        self.assertEqual(bench.expand(self.commands["capture-start"], {"name": "read-1"}),
                         ["/srv/tools/capture", "start", "--name", "read-1"])
        self.assertEqual(bench.expand(self.commands["label"], {"name": "abc"}), ["/srv/tools/label", "--file=abc.bin"])
        self.assertEqual(bench.expand(self.commands["capture-stop"], {}), ["/srv/tools/capture", "stop"])

    def test_value_is_inserted_once(self):
        command = {"id": "x", "argv": ["a", "{a}", "{b}"], "params": {"a": r"\{b\}", "b": "[a-z]+"}}
        self.assertEqual(bench.expand(command, {"a": "{b}", "b": "z"}), ["a", "{b}", "z"])

    def test_bad_values_refused(self):
        start = self.commands["capture-start"]
        for value in ("Read-1", "a" * 41, "", "read;rm", "read 1", None, 5):
            with self.assertRaises(ValueError) as caught:
                bench.expand(start, {"name": value})
            if isinstance(value, str) and value:
                self.assertNotIn(value, str(caught.exception))
        loose = {"id": "x", "argv": ["a", "{v}"], "params": {"v": ".*"}}
        for value in ("a\nb", "a\0b", "a\rb", "x" * 201):
            with self.assertRaises(ValueError):
                bench.expand(loose, {"v": value})

    def test_pattern_must_match_in_full(self):
        unanchored = {"id": "x", "argv": ["a", "{v}"], "params": {"v": "[a-z]+"}}
        with self.assertRaises(ValueError):
            bench.expand(unanchored, {"v": "abc def"})

    def test_job_is_the_gates_folder_and_never_a_param(self):
        command = {"id": "x", "argv": ["/srv/tools/x", "{job}/src", "--name={name}"], "params": {"name": "[a-z/{}]+"}}
        self.assertTrue(bench.uses(command, "job"))
        self.assertFalse(bench.uses(self.commands["capture-start"], "job"))
        self.assertEqual(bench.expand(command, {"name": "abc"}, {"job": "/jobs/run-1"}),
                         ["/srv/tools/x", "/jobs/run-1/src", "--name=abc"])
        # Without a folder (the plan check, the owner's text) {job} stays as written.
        self.assertEqual(bench.expand(command, {"name": "abc"})[1], "{job}/src")
        # A plan cannot set it, and a value that holds {job} is not expanded.
        with self.assertRaisesRegex(ValueError, "no params named: job"):
            bench.expand(command, {"name": "abc", "job": "/etc"}, {"job": "/jobs/run-1"})
        self.assertEqual(bench.expand(command, {"name": "{job}"}, {"job": "/jobs/run-1"})[2], "--name={job}")

    def test_a_plan_cannot_set_the_checkout(self):
        command = {"id": "x", "argv": ["git", "-C", "{checkout}", "status"]}
        self.assertEqual(bench.expand(command, {}, {"checkout": "/srv/clone"})[2], "/srv/clone")
        self.assertEqual(bench.expand(command, {}, {"job": "/jobs/run-1"})[2], "{checkout}")
        with self.assertRaisesRegex(ValueError, "no params named: checkout"):
            bench.expand(command, {"checkout": "/etc"})

    def test_missing_and_extra_params(self):
        with self.assertRaisesRegex(ValueError, "needs params: name"):
            bench.expand(self.commands["capture-start"], {})
        with self.assertRaisesRegex(ValueError, "no params named: other"):
            bench.expand(self.commands["capture-start"], {"name": "a", "other": "b"})
        with self.assertRaisesRegex(ValueError, "params must be an object"):
            bench.expand(self.commands["capture-start"], ["a"])


class PlanTests(unittest.TestCase):
    def problems(self, value, settings=None):
        return bench.plan_problems(value, settings or policy_bench())

    def assertProblem(self, value, text, settings=None):
        problems = self.problems(value, settings)
        self.assertTrue(any(text in p for p in problems), problems)

    def test_valid_plan_passes(self):
        self.assertEqual(self.problems(plan()), [])
        self.assertEqual(self.problems({"steps": [{"kind": "vm", "program": "none", "text": "Look.", "outputs": []}]}), [])

    def test_shape(self):
        self.assertProblem([], "must be an object")
        self.assertProblem(plan(extra=1), "Unknown plan keys: extra")
        self.assertProblem(plan(summary=5), "summary")
        self.assertProblem(plan(summary="x" * 2001), "summary")
        self.assertProblem(plan(steps=[]), "non-empty list")
        self.assertProblem(plan(steps="x"), "non-empty list")

    def test_step_count(self):
        steps = [{"kind": "vm", "program": "none", "text": "Step.", "outputs": []}] * 6
        self.assertProblem(plan(steps=steps), "6 steps; the policy allows 5")
        self.assertEqual(self.problems(plan(steps=steps[:5])), [])

    def test_a_plan_cannot_set_job(self):
        settings = policy_bench(commands=[{"id": "clone", "argv": ["/srv/tools/clone", "{job}/src"]}])
        step = {"kind": "command", "id": "clone", "params": {}, "phase": "before"}
        self.assertEqual(self.problems({"steps": [step]}, settings), [])
        self.assertProblem({"steps": [{**step, "params": {"job": "/etc"}}]}, "Step 1: Bench command clone has no params named: job",
                           settings)

    def test_a_plan_of_bench_commands_only_needs_no_vm_step(self):
        self.assertEqual(self.problems(plan(steps=[plan()["steps"][0]])), [])

    def test_command_steps(self):
        steps = deepcopy(plan()["steps"])
        steps[0]["id"] = "unknown"
        self.assertProblem(plan(steps=steps), "Step 1: no bench command has this id")
        steps = deepcopy(plan()["steps"])
        steps[0]["params"] = {"name": "BAD VALUE"}
        problems = self.problems(plan(steps=steps))
        self.assertTrue(any("Step 1" in p and "param name" in p for p in problems), problems)
        self.assertFalse(any("BAD VALUE" in p for p in problems))
        steps = deepcopy(plan()["steps"])
        del steps[0]["params"]
        self.assertProblem(plan(steps=steps), "needs params: name")
        steps = deepcopy(plan()["steps"])
        steps[0]["phase"] = "during"
        self.assertProblem(plan(steps=steps), "phase must be before or after")
        steps = deepcopy(plan()["steps"])
        steps[0]["argv"] = ["/bin/x"]
        self.assertProblem(plan(steps=steps), "a command step is")

    def test_phase_order(self):
        steps = deepcopy(plan()["steps"])
        steps[0]["phase"] = "after"
        self.assertProblem(plan(steps=steps), "Step 1: an after step must come after the last VM step")
        steps = deepcopy(plan()["steps"])
        steps[3]["phase"] = "before"
        self.assertProblem(plan(steps=steps), "Step 4: a before step must come before the first VM step")
        steps = deepcopy(plan()["steps"])
        steps.insert(2, {"kind": "command", "id": "capture-stop", "params": {}, "phase": "after"})
        self.assertProblem(plan(steps=steps), "Step 3: an after step")

    def agents(self, *ids):
        return policy_bench(agents=[{"id": i, "task": "Task " + i} for i in ids])

    def test_the_agent_of_a_vm_step(self):
        one, two = self.agents("cli"), self.agents("cli", "gui")
        step = {"kind": "vm", "program": "none", "text": "Do it.", "outputs": []}
        self.assertEqual(self.problems({"steps": [step]}, one), [])  # one agent: the step may leave it out
        self.assertEqual(self.problems({"steps": [dict(step, agent="cli")]}, one), [])
        self.assertEqual(self.problems({"steps": [dict(step, agent="gui")]}, two), [])
        self.assertEqual(self.problems({"steps": [step]}, policy_bench()), [])  # no agents named: as before

    def test_the_agent_of_a_vm_step_refused(self):
        one, two = self.agents("cli"), self.agents("cli", "gui")
        step = {"kind": "vm", "program": "none", "text": "Do it.", "outputs": []}
        self.assertProblem({"steps": [dict(step, agent="gui")]}, "Step 1: agent must be one of: cli", one)
        self.assertProblem({"steps": [dict(step, agent="")]}, "agent must be one of", one)
        self.assertProblem({"steps": [dict(step, agent=None)]}, "agent must be one of", one)
        self.assertProblem({"steps": [dict(step, agent=["cli"])]}, "agent must be one of", one)
        self.assertProblem({"steps": [dict(step, agent="cli")]}, "none (the policy names no agent)", policy_bench())
        self.assertProblem({"steps": [dict(step, agent="default")]}, "agent must be one of", policy_bench())
        self.assertProblem({"steps": [step]}, "Step 1: the policy has several agents; the step must name one of: cli, gui", two)

    def test_one_batch_is_one_job_for_one_agent(self):
        two = self.agents("cli", "gui")
        a = {"kind": "vm", "program": "none", "text": "A.", "outputs": ["a.bin"], "agent": "cli"}
        b = {"kind": "vm", "program": "none", "text": "B.", "outputs": ["b.bin"], "agent": "gui"}
        self.assertEqual(self.problems({"steps": [a, dict(b, agent="cli")]}, two), [])
        self.assertProblem({"steps": [a, b]}, "name several agents (cli, gui); one batch is one job for one agent", two)
        # One step without an agent and one with: the policy has one agent, so both mean it.
        one = self.agents("cli")
        self.assertEqual(self.problems({"steps": [dict(a), {"kind": "vm", "program": "none", "text": "B.", "outputs": []}]}, one), [])
        # With several agents a step that leaves it out is refused, so it cannot hide a second agent.
        self.assertProblem({"steps": [a, {"kind": "vm", "program": "none", "text": "B.", "outputs": []}]}, "must name one of", two)

    def test_plan_agent(self):
        step = {"kind": "vm", "program": "none", "text": "Do it.", "outputs": []}
        self.assertEqual(bench.plan_agent({"steps": [dict(step, agent="gui")]}, self.agents("cli", "gui")), "gui")
        self.assertEqual(bench.plan_agent({"steps": [step]}, self.agents("cli")), "cli")
        self.assertIsNone(bench.plan_agent({"steps": [step]}, policy_bench()))

    def test_vm_steps(self):
        def vm(**fields):
            step = {"kind": "vm", "program": "none", "text": "Do it.", "outputs": ["a.bin"]}
            step.update(fields)
            return plan(steps=[step])
        self.assertProblem(vm(text=""), "text must be")
        self.assertProblem(vm(text="x" * 4001), "text must be")
        self.assertProblem(vm(outputs="a.bin"), "outputs must be a list")
        for name in ("a/b", "..", ".", "", "a b", "x" * 101, 5):
            self.assertProblem(vm(outputs=[name]), "output names are")
        self.assertProblem(vm(extra=1), "a VM step is {")
        steps = [{"kind": "vm", "program": "none", "text": "A.", "outputs": ["a.bin"]}, {"kind": "vm", "program": "none", "text": "B.", "outputs": ["a.bin"]}]
        self.assertProblem(plan(steps=steps), "Step 2: output a.bin is named twice")
        self.assertProblem(plan(steps=[{"kind": "shell", "text": "x"}]), "kind must be command or vm")
        self.assertProblem(plan(steps=["x"]), "Step 1 must be an object")


    def test_a_vm_step_names_its_program(self):
        named = {"kind": "vm", "text": "Read it.", "outputs": [], "program": "Example CPS", "version": "1.0",
                 "model": "Example-1"}
        self.assertEqual(self.problems({"steps": [named]}), [])
        self.assertEqual(self.problems({"steps": [{"kind": "vm", "text": "Build it.", "outputs": [], "program": "none"}]}),
                         [])
        without = {k: v for k, v in named.items() if k != "program"}
        self.assertProblem({"steps": [without]}, "Step 1: program is required")
        for field in ("version", "model"):
            self.assertProblem({"steps": [{k: v for k, v in named.items() if k != field}]},
                               "Step 1: a step that drives a vendor program names its " + field)
            other = "model" if field == "version" else "version"
            self.assertProblem({"steps": [{k: v for k, v in dict(named, program="none").items() if k != other}]},
                               "program none names no version or model")
        for field in ("program", "version", "model"):
            for bad in ("", "  ", "Secret-Tool" + "x" * 90, "Secret\nTool", "Secret\x7fTool", "Secret\u2028Tool", 5, None):
                problems = self.problems({"steps": [dict(named, **{field: bad})]})
                self.assertTrue(any(field + " must be 1..100 characters" in p for p in problems), (field, bad, problems))
                self.assertFalse(any("Secret" in p for p in problems), problems)

    def test_optional_outputs(self):
        def vm(outputs, optional):
            return {"steps": [{"kind": "vm", "text": "Read; export the zones when there are any.", "program": "none",
                               "outputs": outputs, "optional": optional}]}
        self.assertEqual(self.problems(vm(["read-1.img", "zones-1.csv"], ["zones-1.csv"])), [])
        self.assertEqual(self.problems(vm(["read-1.img"], [])), [])
        self.assertProblem(vm(["read-1.img"], ["zones-1.csv"]), "Step 1: optional output zones-1.csv is not one of")
        self.assertProblem(vm(["read-1.img", "zones-1.csv"], ["zones-1.csv", "zones-1.csv"]),
                           "optional output zones-1.csv is named twice")
        for bad in ("zones-1.csv", [5], {"zones-1.csv": True}, None):
            self.assertProblem(vm(["read-1.img", "zones-1.csv"], bad), "optional must be a list of output names")
        self.assertProblem(vm(["zones-1.csv"], ["zones-1.csv"]), "Step 1: every output is optional")
        self.assertProblem(vm(["a.csv", "b.csv"], ["b.csv", "a.csv"]), "every output is optional")
        self.assertProblem(vm([{"name": "a.csv"}], ["a.csv"]), "output names are")
        self.assertEqual(self.problems({"steps": [{"kind": "vm", "text": "Look.", "program": "none", "outputs": []}]}), [])


def input_plan(*steps_inputs):
    """plan() with these inputs in its two VM steps."""
    steps = deepcopy(plan()["steps"])
    for step, inputs in zip(steps[1:3], steps_inputs):
        step["inputs"] = inputs
    return plan(steps=steps)


class InputPlanTests(unittest.TestCase):
    def problems(self, *steps_inputs):
        return bench.plan_problems(input_plan(*steps_inputs), policy_bench())

    def test_relative_paths_pass_and_a_path_in_two_steps_is_one_input(self):
        five = ["defaults/factory.dat", "a.dat", "b.dat", "c.dat", "d.dat"]
        self.assertEqual(self.problems(five, five), [])
        self.assertEqual(bench.inputs_of(input_plan(five, ["a.dat"])), five)

    def test_what_is_no_relative_path_or_no_usable_name_is_refused(self):
        for inputs in ("a.dat", [3], ["/etc/a.dat"], ["../a.dat"], ["x/../a.dat"], ["x//a.dat"], ["./a.dat"],
                       ["x\\a.dat"], ["a\nb"], ["x/" * 200 + "a"], ["a.dat", "a.dat"], ["a b.dat"], ["a."], ["aux.txt"],
                       ["x/COM1"], ["a.dat", "b.dat", "c.dat", "d.dat", "e.dat", "f.dat"], ["x/A.dat", "y/a.dat"],
                       ["x/" + remote.temporary_name("cfg"), "y/CFG"]):
            with self.subTest(inputs=inputs):
                self.assertTrue(self.problems(inputs))

    def test_names_that_collide_across_steps_are_refused(self):
        self.assertTrue(self.problems(["x/a.dat"], ["y/a.dat"]))


class JobTests(unittest.TestCase):
    def job(self, **kwargs):
        args = {"run_id": RUN_ID, "n": 2, "plan": plan(), "approved_by": "owner", "now": NOW, "wait_seconds": 3600}
        args.update(kwargs)
        return bench.job_document(**args)

    def test_job_document(self):
        job = self.job()
        self.assertEqual(job["job_id"], "abcdef01-2")
        self.assertEqual(job["schema_version"], 1)
        self.assertIs(job["approved"], True)
        self.assertEqual(job["approved_at"], "2026-01-02T03:04:05Z")
        self.assertEqual(job["deadline_at"], "2026-01-02T04:04:05Z")
        self.assertEqual(job["steps"], [{"n": 1, "text": "Read the radio in the vendor software.", "outputs": ["read-1.img"],
                                         "program": "Example CPS", "version": "1.0", "model": "Example-1"},
                                        {"n": 2, "text": "Save the log.", "outputs": ["read-1.log"], "program": "none"}])
        self.assertEqual(job["expected"], ["read-1.img", "read-1.log"])
        json.dumps(job)

    def test_optional_outputs_are_not_expected(self):
        job = self.job(plan=optional_plan())
        self.assertEqual(job["steps"][1]["optional"], ["zones-1.csv"])
        self.assertEqual(job["expected"], ["read-1.img", "read-1.log"])
        text = bench.sheet_text(job)
        self.assertIn("Optional: zones-1.csv", text)
        finish = text.split("## When you finish")[1]
        expected = next(line for line in finish.splitlines() if "read-1.img" in line)
        self.assertNotIn("zones-1.csv", expected)

    def test_inputs_go_into_the_job_and_the_sheet_by_name_and_hash(self):
        record = {"path": "private-folder/factory.dat", "root": "data", "name": "factory.dat", "sha256": "ab" * 32,
                  "bytes": 7}
        job = self.job(plan=input_plan(["private-folder/factory.dat"]), inputs=[record])
        self.assertEqual(job["inputs"], [{"name": "factory.dat", "sha256": "ab" * 32, "bytes": 7}])
        self.assertEqual(job["steps"][0]["inputs"], ["factory.dat"])
        self.assertNotIn("inputs", job["steps"][1])
        text = bench.sheet_text(job)
        self.assertIn("factory.dat: sha256 " + "ab" * 32 + ", 7 bytes", text)
        self.assertIn("Inputs in in/: factory.dat", text)
        self.assertNotIn("private-folder", text + json.dumps(job))  # the source path stays with the factory

    def test_a_job_without_inputs_has_no_trace_of_them(self):
        job = self.job(plan=input_plan([]), inputs=[])
        self.assertEqual(job, self.job())
        self.assertNotIn("in/", bench.sheet_text(job))

    def test_the_job_names_its_agent(self):
        self.assertNotIn("agent", self.job())
        job = self.job(agent="gui")
        self.assertEqual(job["agent"], "gui")
        json.dumps(job)
        text = bench.sheet_text(job)
        self.assertIn("This job is for the agent gui. Any other agent leaves it alone.", text)
        self.assertNotIn("for the agent", bench.sheet_text(self.job()))
        for bad in ("", "GUI", "a b", 3, "x" * 21):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.job(agent=bad)

    def test_other_time_zone_is_stored_as_utc(self):
        local = NOW.astimezone(timezone(timedelta(hours=2)))
        self.assertEqual(self.job(now=local)["created_at"], "2026-01-02T03:04:05Z")

    def test_job_document_refusals(self):
        for kwargs in ({"run_id": "short"}, {"run_id": "ABC_DEF!0000"}, {"n": 0}, {"n": True}, {"approved_by": " "},
                       {"now": NOW.replace(tzinfo=None)}, {"wait_seconds": 0}):
            with self.assertRaises(ValueError, msg=str(kwargs)):
                self.job(**kwargs)

    def test_sheet_text(self):
        text = bench.sheet_text(self.job())
        self.assertIn("# Job abcdef01-2", text)
        self.assertIn("1. Read the radio in the vendor software.", text)
        self.assertIn("Outputs in out/: read-1.log", text)
        self.assertIn("Program: Example CPS, version 1.0, radio model Example-1.", text)
        self.assertIn("Program: none.", text)
        self.assertNotIn("Optional", text)
        self.assertIn("Do not ask again", text)
        self.assertIn("last line is DONE", text)
        self.assertNotIn("capture-start", text)
        self.assertIn("## Work folder", text)
        self.assertIn("C:\\work\\abcdef01-2", text)
        self.assertIn("Never build or run project code in the job folder on the share", text)

    def test_the_plan_prompts_leave_the_work_folder_to_the_sheet(self):
        root = Path(__file__).resolve().parent.parent
        for prompt in ("rcf-bench/commands/plan.md", "rcf-analyze/commands/experiment.md"):
            text = (root / prompt).read_text(encoding="utf-8")
            self.assertIn("local work folder, not on the share", text, prompt)
            self.assertNotIn(bench.WORK_ROOT, text, prompt)


class StatusTests(unittest.TestCase):
    def state(self, **files):
        return bench.job_status({k.replace("_md", ".md"): v for k, v in files.items()})

    def test_states(self):
        self.assertEqual(self.state()["state"], "waiting")
        self.assertEqual(self.state(CLAIMED=None)["state"], "waiting")
        self.assertEqual(self.state(CLAIMED=b"agent 2026")["state"], "claimed")
        self.assertEqual(self.state(CLAIMED=b"x", RESULTS_md=b"Working.\n")["state"], "claimed")
        self.assertEqual(self.state(CLAIMED=b"x", RESULTS_md=b"Did it.\nDONE\n\n")["state"], "done")
        self.assertEqual(self.state(CLAIMED=b"x", FAILED=b"No radio.")["state"], "failed")
        self.assertEqual(self.state(CLAIMED=b"x", CANCELLED=b"")["state"], "cancelled")

    def test_fail_closed(self):
        self.assertEqual(self.state(CLAIMED=b"x", RESULTS_md=b"DONE\n", FAILED=b"x")["state"], "failed")
        self.assertEqual(self.state(CLAIMED=b"x", RESULTS_md=b"DONE\n", CANCELLED=b"")["state"], "cancelled")
        self.assertEqual(self.state(RESULTS_md=b"DONE\n")["state"], "failed")
        self.assertEqual(self.state(CLAIMED=b"x", RESULTS_md=b"\xff\xfe")["state"], "failed")
        self.assertEqual(self.state(CLAIMED=b"x", RESULTS_md=b"DONE\nmore")["state"], "claimed")
        self.assertEqual(self.state(CLAIMED=b"x", RESULTS_md=b"NOT DONE")["state"], "claimed")
        with self.assertRaises(ValueError):
            bench.job_status({"RESULT.json": b"{}"})

    def test_reason_never_holds_content(self):
        status = self.state(CLAIMED=b"x", FAILED=b"secret-detail")
        self.assertNotIn("secret-detail", status["reason"])


class VerifyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="rcf-bench-")
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.job = bench.job_document(RUN_ID, 1, plan(), "owner", NOW, 3600)
        (self.dir / "out").mkdir()
        self.files = {"read-1.img": b"\x00\x01image", "read-1.log": b"log\n"}
        for name, data in self.files.items():
            (self.dir / "out" / name).write_bytes(data)
        self.result = {"schema_version": 1, "job_id": self.job["job_id"], "notes": "",
                       "files": [{"name": n, "sha256": hashlib.sha256(d).hexdigest(), "bytes": len(d)}
                                 for n, d in self.files.items()]}
        self.write()

    def write(self):
        (self.dir / "RESULT.json").write_text(json.dumps(self.result), encoding="utf-8")

    def problems(self):
        return bench.verify_outputs(self.dir, self.job)

    def assertProblem(self, text):
        problems = self.problems()
        self.assertTrue(any(text in p for p in problems), problems)

    def test_complete_outputs_pass(self):
        self.assertEqual(self.problems(), [])

    def test_result_json_with_a_utf8_bom_passes(self):
        # Windows PowerShell 5.1 writes UTF-8 with a BOM; a live GUI agent's RESULT.json was refused for it.
        (self.dir / "RESULT.json").write_bytes(b"\xef\xbb\xbf" + json.dumps(self.result).encode("utf-8"))
        self.assertEqual(self.problems(), [])
        (self.dir / "RESULT.json").write_bytes(b"\xef\xbb\xbf\xef\xbb\xbf" + json.dumps(self.result).encode("utf-8"))
        self.assertProblem("not valid JSON")

    def test_extra_file_with_valid_name_passes_when_listed(self):
        (self.dir / "out" / "extra.txt").write_bytes(b"x")
        self.result["files"].append({"name": "extra.txt", "sha256": hashlib.sha256(b"x").hexdigest(), "bytes": 1})
        self.write()
        self.assertEqual(self.problems(), [])

    def test_result_json(self):
        (self.dir / "RESULT.json").unlink()
        self.assertProblem("RESULT.json is missing")
        (self.dir / "RESULT.json").write_text("{", encoding="utf-8")
        self.assertProblem("not valid JSON")
        (self.dir / "RESULT.json").write_bytes(b"\xff")
        self.assertProblem("not valid JSON")
        self.result["extra"] = 1
        self.write()
        self.assertProblem("must be {schema_version")

    def test_result_fields(self):
        self.result.update(schema_version=2, job_id="other-1", notes=5)
        self.write()
        self.assertProblem("schema_version must be 1")
        self.assertProblem("names another job")
        self.assertProblem("notes must be text")
        self.result["files"] = {}
        self.write()
        self.assertProblem("files must be a list")

    def test_file_entries(self):
        good = deepcopy(self.result["files"])
        for entry, text in (({"name": "a"}, "must be {name, sha256, bytes}"),
                            ({"name": "../a", "sha256": "0" * 64, "bytes": 1}, "not a valid output name"),
                            ({"name": "read-1.img", "sha256": "0" * 64, "bytes": 1}, "listed twice"),
                            ({"name": "b", "sha256": "ABC", "bytes": 1}, "sha256 must be"),
                            ({"name": "c", "sha256": "0" * 64, "bytes": -1}, "bytes must be")):
            self.result["files"] = good + [entry]
            self.write()
            self.assertProblem(text)

    def test_unlisted_and_missing_files(self):
        (self.dir / "out" / "stray.bin").write_bytes(b"x")
        self.assertProblem("out/stray.bin is not listed")
        (self.dir / "out" / "stray.bin").unlink()
        (self.dir / "out" / "read-1.log").unlink()
        self.assertProblem("read-1.log is listed in RESULT.json but not in out/")
        self.assertProblem("Expected output read-1.log is missing")

    def test_expected_but_never_listed(self):
        (self.dir / "out" / "read-1.log").unlink()
        self.result["files"] = self.result["files"][:1]
        self.write()
        self.assertEqual(self.problems(), ["Expected output read-1.log is missing"])

    def test_an_absent_optional_output_passes(self):
        self.job = bench.job_document(RUN_ID, 1, optional_plan(), "owner", NOW, 3600)
        self.assertEqual(self.problems(), [])  # zones-1.csv was not made
        data = b"zone\n"
        (self.dir / "out" / "zones-1.csv").write_bytes(data)
        self.result["files"].append({"name": "zones-1.csv", "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)})
        self.write()
        self.assertEqual(self.problems(), [])  # made, and delivered
        (self.dir / "out" / "read-1.img").unlink()
        self.result["files"] = [f for f in self.result["files"] if f["name"] != "read-1.img"]
        self.write()
        self.assertEqual(self.problems(), ["Expected output read-1.img is missing"])

    def test_size_and_hash(self):
        (self.dir / "out" / "read-1.log").write_bytes(b"LOG\n")
        self.assertProblem("out/read-1.log does not match its sha256")
        (self.dir / "out" / "read-1.log").write_bytes(b"longer\n")
        self.assertProblem("out/read-1.log has 7 bytes")

    def test_links_and_folders_refused(self):
        (self.dir / "out" / "read-1.log").unlink()
        os.symlink(self.dir / "RESULT.json", self.dir / "out" / "read-1.log")
        self.assertProblem("out/read-1.log is not a regular file")
        (self.dir / "out" / "sub").mkdir()
        self.assertProblem("out/sub is not a regular file")

    def test_out_must_be_a_folder(self):
        for name in self.files:
            (self.dir / "out" / name).unlink()
        (self.dir / "out").rmdir()
        self.assertProblem("Expected output read-1.img is missing")
        (self.dir / "out").write_bytes(b"")
        self.assertProblem("out is not a folder")

    def test_large_result_refused(self):
        with patch.object(bench, "RESULT_MAX_BYTES", 10):
            self.assertProblem("RESULT.json is larger than")


if __name__ == "__main__":
    unittest.main()
