"""Gate actions of the rcf-bench workflow (docs/bench.md, "rcf-bench workflow"). The bench host is tests/sshstub.py:
no network, no real SSH. Names and values are invented."""
from __future__ import annotations

import base64
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / ".shared"))
from sshstub import SshStub  # noqa: E402
import analyze  # noqa: E402
import ask  # noqa: E402
import bench  # noqa: E402
import bench_gates  # noqa: E402
import rcf  # noqa: E402

RUN_ID = "abcdef01-2345-6789-abcd-ef0123456789"
OTHER_RUN = "99999999-0000-0000-0000-000000000000"
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
TOUCH = shutil.which("touch") or "/usr/bin/touch"
FALSE = shutil.which("false") or "/usr/bin/false"
CAT = shutil.which("cat") or "/bin/cat"
SECRET = "INVENTED-OUTPUT-CONTENT"


# A stand-in for virsh and the QEMU guest agent behind it. It reads and writes the scenario in $VIRSH_SCENARIO (JSON)
# and logs each call, as argv after "-c <uri>", in $VIRSH_SCENARIO.log. Scenario keys: domain (a domstate text, or
# null for a missing domain), start_fails, ping_failures (calls that fail before the first ping answers), task (State,
# RunLevel, LogonType; null for a missing task), starts_task (Start-ScheduledTask makes the task Running),
# read_failures (task reads that exit with 1), slow_status (status calls that say "not exited"), raw_out (text
# the task read prints instead), raw_answer (what the guest agent prints instead of JSON), start_exit (exit code of
# Start-ScheduledTask), fingerprint (the answer of the fingerprint check, "present" or "absent"), tools_failures (checks
# that exit with 1).
FAKE_VIRSH = """#!{python} -I
import base64, json, os, sys
path = os.environ["VIRSH_SCENARIO"]
with open(path, encoding="utf-8") as f:
    sc = json.load(f)
args = sys.argv[1:]
uri = None
if args[:1] == ["-c"]:
    uri, args = args[1], args[2:]
with open(path + ".log", "a", encoding="utf-8") as f:
    f.write(json.dumps({{"uri": uri, "args": args}}) + "\\n")

def save():
    with open(path, "w", encoding="utf-8") as f:
        json.dump(sc, f)

def answer(value):
    print(json.dumps({{"return": value}}))
    sys.exit(0)

if args[0] == "domstate":
    if sc["domain"] is None:
        sys.stderr.write("error: failed to get domain\\n")
        sys.exit(1)
    print(sc["domain"])
elif args[0] == "start":
    if sc.get("start_fails"):
        sys.stderr.write("error: cannot start\\n")
        sys.exit(1)
    sc["domain"] = "running"
    save()
elif args[0] == "qemu-agent-command":
    command = json.loads(args[2])
    if sc["domain"] != "running" or sc.get("ping_failures", 0) > 0 and command["execute"] == "guest-ping":
        if command["execute"] == "guest-ping" and sc.get("ping_failures", 0) > 0:
            sc["ping_failures"] -= 1
            save()
        sys.stderr.write("error: Guest agent is not responding\\n")
        sys.exit(1)
    if sc.get("raw_answer") is not None:
        print(sc["raw_answer"])
        sys.exit(0)
    if command["execute"] == "guest-ping":
        answer({{}})
    elif command["execute"] == "guest-exec":
        script = command["arguments"]["arg"][-1]
        sc["pid"] = sc.get("pid", 100) + 1
        sc.setdefault("execs", {{}})[str(sc["pid"])] = ("start" if "Start-ScheduledTask" in script
                                                         else "tools" if "Test-Path" in script else "read")
        save()
        answer({{"pid": sc["pid"]}})
    elif command["execute"] == "guest-exec-status":
        kind = sc["execs"][str(command["arguments"]["pid"])]
        if sc.get("slow_status", 0) > 0:
            sc["slow_status"] -= 1
            save()
            answer({{"exited": False}})
        code, out = 0, ""
        if kind == "start":
            code = sc.get("start_exit", 0)
            if sc.get("starts_task") and sc["task"]:
                sc["task"]["State"] = "Running"
        elif kind == "tools":
            if sc.get("tools_failures", 0) > 0:
                sc["tools_failures"] -= 1
                code = 1
            else:
                out = sc.get("fingerprint", "absent")
        elif sc.get("read_failures", 0) > 0:
            sc["read_failures"] -= 1
            code = 1
        elif sc.get("raw_out") is not None:
            out = sc["raw_out"]
        elif sc["task"] is None:
            out = json.dumps({{"found": False}})
        else:
            out = json.dumps({{"found": True, **sc["task"]}})
        save()
        answer({{"exited": True, "exitcode": code, "out-data": base64.b64encode(out.encode()).decode()}})
    else:
        sys.exit(2)
else:
    sys.exit(2)
"""


def make_job_key(folder, name="job-key"):
    """A new unencrypted ed25519 key in folder, mode 0600, as docs/bench.md says to make the job signing key."""
    key = Path(folder) / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "rcf-bench-job", "-f", str(key)], check=True)
    return key


# The VM's side of a signed job (docs/bench-agent.md, "Check the job"; docs/bench.md, "Job signing key"). The VM follows
# the documents, so these live with the tests that hold the documents equal to them and run them against the gate.
JOB_SIGNER = "rcf-bench-job"  # the principal of the factory's key in the VM's allowed signers file
SIGNED_FILES = ("JOB.json", "SHEET.md")  # in the order the verified message joins them


def allowed_signers_line(public_key):
    return JOB_SIGNER + ' namespaces="' + bench.JOB_NAMESPACE + '" ' + public_key.strip()


def verify_argv(ssh_keygen, signers, signature):
    return [ssh_keygen, "-Y", "verify", "-f", signers, "-I", JOB_SIGNER, "-n", bench.JOB_NAMESPACE, "-s", signature]


def signers_of(key):
    return allowed_signers_line(Path(str(key) + ".pub").read_text(encoding="utf-8"))


class MemoryState:
    def __init__(self):
        self.revision, self.value = 0, {}

    def get(self):
        return self.revision, deepcopy(self.value)

    def put(self, revision, value):
        if revision != self.revision:
            raise ValueError("CAS conflict")
        self.revision += 1
        self.value = deepcopy(value)


def bench_policy(**overrides):
    base = {"host_env": "FACTORY_BENCH_HOST", "jobs_env": "FACTORY_BENCH_JOBS",
            "commands": [{"id": "mark", "argv": [TOUCH, "{name}"], "params": {"name": "^[a-z0-9-]{1,40}$"},
                          "timeout_seconds": 30},
                         {"id": "fail", "argv": [FALSE], "timeout_seconds": 30}],
            "max_steps": 10, "wait_seconds": 3600, "poll_seconds": 60, "lock_wait_seconds": 0}
    base.update(overrides)
    return base


def vm_plan(**overrides):
    base = {"summary": "Mark, read, mark again.",
            "steps": [{"kind": "command", "id": "mark", "params": {"name": "before-1"}, "phase": "before"},
                      {"kind": "vm", "program": "Example CPS", "version": "1.0", "model": "Example-1",
                       "text": "Read the radio and save the image.", "outputs": ["read-1.img"]},
                      {"kind": "command", "id": "mark", "params": {"name": "after-1"}, "phase": "after"}]}
    base.update(overrides)
    return base


def record(decision="approve", text="", by=None, via="cli"):
    data = {"via": via, "occurrence": "occ-1", "answer": {"decision": decision, "text": text}}
    if by is not None:
        data["by"] = by
    return {"events": [{"event_order": 3, "event_type": "wait_answered", "step_name": "approve", "data": data,
                        "created_at": "2026-01-02T03:00:00.000Z"},
                       {"event_order": 1, "event_type": "wait_answered", "step_name": "other", "data": {}}]}


class BenchCase(unittest.TestCase):
    """A git checkout with the bench policy, a stub bench host with a jobs folder, a state in memory."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="rcf-bench-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.write_policy(bench_policy())
        self.git("add", "-A")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@localhost", "-c", "commit.gpgsign=false",
                 "commit", "-qm", "init")
        self.stub = SshStub()
        self.stub.__enter__()
        self.addCleanup(self.stub.__exit__, None, None, None)
        self.jobs = Path(self.stub.path("jobs"))
        self.jobs.mkdir()
        self.key = make_job_key(self.root)
        self.env = {"FACTORY_BENCH_HOST": self.stub.alias, "FACTORY_BENCH_JOBS": str(self.jobs),
                    bench.JOB_KEY_ENV: str(self.key)}
        # Archon's environment files and the signing variable must not come from this machine.
        home = patch.dict(os.environ, {"ARCHON_HOME": str(self.root / "archon-home")})
        home.start()
        self.addCleanup(home.stop)
        os.environ.pop("FACTORY_SIGNING_CONFIG", None)
        self.state = MemoryState()
        self.now = NOW
        self.live = {}
        self.notices: list[str] = []
        self.gates = self.make()

    def make(self, archon=None):
        gates = bench_gates.BenchGates(cwd=self.repo, artifacts=self.root / "artifacts", run_id=RUN_ID, state=self.state,
                                       archon=archon, clock=lambda: self.now, environ=self.env,
                                       live=lambda run: self.live.get(run, True))
        gates.notice = lambda key, text, **labels: self.notices.append(text)
        return gates

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True, text=True).stdout

    def write_policy(self, bench, extra=None):
        folder = self.repo / ".archon"
        folder.mkdir(exist_ok=True)
        (folder / "radio-cps-factory.json").write_text(json.dumps({"bench": bench, **(extra or {})}), encoding="utf-8")

    def artifact(self, name):
        return (self.root / "artifacts" / name).read_text(encoding="utf-8")

    # -- steps of a run
    def planned(self, plan=None):
        self.gates.bench_preflight({})
        self.gates.bench_plan_start({})
        self.assertEqual(self.gates.bench_plan_check({"report": plan or vm_plan()})["status"], "PASS")
        return self.gates.bench_plan_result({})

    def dispatched(self, plan=None, **answer):
        self.planned(plan)
        with patch.object(self.gates, "run_record", return_value=record(**answer)):
            return self.gates.bench_dispatch({"decision": {"decision": answer.get("decision", "approve"),
                                                           "text": answer.get("text", "")}})

    def job_dir(self):
        return self.jobs / (RUN_ID[:8] + "-1")

    def vm_agent_done(self, content=b"image bytes " + SECRET.encode(), listed=None):
        folder = self.job_dir()
        (folder / "out").mkdir()
        (folder / "out" / "read-1.img").write_bytes(content)
        entry = listed or {"name": "read-1.img", "sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content)}
        (folder / "CLAIMED").write_text("vm-agent 2026-01-02\n", encoding="utf-8")
        (folder / "RESULT.json").write_text(json.dumps({"schema_version": 1, "job_id": RUN_ID[:8] + "-1",
                                                        "files": [entry], "notes": SECRET}), encoding="utf-8")
        (folder / "RESULTS.md").write_text("Read the radio. " + SECRET + "\nDONE\n", encoding="utf-8")


class PreflightTests(BenchCase):
    def test_preflight_passes_and_records_the_policy_without_machine_values(self):
        result = self.gates.bench_preflight({})
        self.assertTrue(result["ready"])
        self.assertEqual([c["id"] for c in json.loads(result["commands"])], ["mark", "fail"])
        self.assertEqual(result["max_steps"], 10)
        self.assertEqual(self.state.value["context"]["bench"], bench_policy())
        for text in (self.artifact("preflight.json"), json.dumps(self.state.value)):
            self.assertNotIn(self.stub.alias, text)
            self.assertNotIn(str(self.jobs), text)

    def refused(self, *parts):
        with self.assertRaises(ValueError) as caught:
            self.gates.bench_preflight({})
        for part in parts:
            self.assertIn(part, str(caught.exception))
        self.assertNotIn("context", self.state.value)
        return str(caught.exception)

    def test_a_policy_without_bench_is_refused(self):
        (self.repo / ".archon" / "radio-cps-factory.json").write_text("{}", encoding="utf-8")
        self.refused("has no bench key")

    def test_an_invalid_bench_policy_is_refused(self):
        self.write_policy(bench_policy(poll_seconds=5))
        self.refused("Bench policy", "poll_seconds")

    def test_a_wait_the_loop_cannot_hold_is_refused(self):
        self.write_policy(bench_policy(wait_seconds=604800, poll_seconds=10))
        self.refused("status checks", str(bench_gates.VM_WAIT_ITERATIONS))

    def test_unset_machine_variables_are_named(self):
        del self.env["FACTORY_BENCH_HOST"]
        self.refused("FACTORY_BENCH_HOST", "~/.archon/.env", "archon serve", "wake")

    def test_a_failed_ssh_connection_is_refused(self):
        self.stub.set_mode("fail")
        message = self.refused("SSH to the bench host (FACTORY_BENCH_HOST) failed")
        self.assertNotIn(self.stub.alias, message)

    def test_a_missing_jobs_folder_is_refused(self):
        self.jobs.rmdir()
        self.refused("jobs folder (FACTORY_BENCH_JOBS) is missing or not writable")

    def test_a_vm_that_is_not_running_is_refused(self):
        self.write_policy(bench_policy(vm_env="FACTORY_BENCH_VM"))
        self.env["FACTORY_BENCH_VM"] = "bench-vm"
        tools = self.root / "tools"
        tools.mkdir()
        virsh = tools / "virsh"
        virsh.write_text("#!/bin/sh\necho \"$VIRSH_STATE\"\n", encoding="utf-8")
        virsh.chmod(0o755)
        with patch.dict(os.environ, {"PATH": str(tools) + os.pathsep + os.environ["PATH"], "VIRSH_STATE": "shut off"}):
            self.refused("VM (FACTORY_BENCH_VM) is not running")
            os.environ["VIRSH_STATE"] = "running"
            self.assertTrue(self.gates.bench_preflight({})["ready"])

    def libvirt(self, uri_env=True):
        self.write_policy(bench_policy(vm_env="FACTORY_BENCH_VM", **({"libvirt_uri_env": "FACTORY_BENCH_LIBVIRT_URI"}
                                                                      if uri_env else {})))
        self.env["FACTORY_BENCH_VM"] = "bench-vm"
        tools = self.root / "tools"
        tools.mkdir()
        virsh = tools / "virsh"  # "running" only for the expected arguments
        virsh.write_text('#!/bin/sh\nif [ "$*" = "$VIRSH_EXPECT" ]; then echo running; else echo "shut off"; fi\n',
                         encoding="utf-8")
        virsh.chmod(0o755)
        return patch.dict(os.environ, {"PATH": str(tools) + os.pathsep + os.environ["PATH"]})

    def test_a_libvirt_uri_is_passed_to_virsh(self):
        with self.libvirt():
            self.env["FACTORY_BENCH_LIBVIRT_URI"] = "qemu:///system"
            os.environ["VIRSH_EXPECT"] = "-c qemu:///system domstate bench-vm"
            self.assertTrue(self.gates.bench_preflight({})["ready"])

    def test_without_a_libvirt_uri_virsh_uses_its_default(self):
        with self.libvirt(uri_env=False):
            os.environ["VIRSH_EXPECT"] = "domstate bench-vm"
            self.assertTrue(self.gates.bench_preflight({})["ready"])

    def test_an_invalid_or_unset_libvirt_uri_is_refused(self):
        with self.libvirt():
            os.environ["VIRSH_EXPECT"] = "never"
            self.refused("FACTORY_BENCH_LIBVIRT_URI")  # named by the policy, not set
            for bad in ("qemu+ssh://host/system", "qemu:///system; true", "-c x", "QEMU:///system"):
                with self.subTest(bad):
                    self.env["FACTORY_BENCH_LIBVIRT_URI"] = bad
                    self.refused("FACTORY_BENCH_LIBVIRT_URI must be a libvirt URI")
        self.assertFalse(any("domstate" in (c["command"] or "") for c in self.stub.calls()))

    def test_the_policy_names_the_libvirt_variable_correctly(self):
        bench_gates.bench.validate_bench(bench_policy(libvirt_uri_env="FACTORY_BENCH_LIBVIRT_URI"))
        for bad in ("qemu:///system", "", 3):
            with self.subTest(bad), self.assertRaises(ValueError) as caught:
                bench_gates.bench.validate_bench(bench_policy(libvirt_uri_env=bad))
            self.assertIn("libvirt_uri_env must name an environment variable", str(caught.exception))

    def test_a_tracked_agent_settings_file_is_refused(self):
        (self.repo / ".claude").mkdir()
        (self.repo / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
        self.git("add", "-A")
        self.refused("tracks .claude/settings.json")


class DenialTests(BenchCase):
    def test_denials_cover_ssh_and_finish_removes_them(self):
        self.gates.bench_preflight({})
        self.assertEqual(self.gates.bench_denials({}), {"written": True})
        rules = json.loads((self.repo / ".claude" / "settings.json").read_text(encoding="utf-8"))["permissions"]["deny"]
        ssh = os.path.realpath(os.path.expanduser("~/.ssh"))
        self.assertIn("Read(/" + ssh + "/**)", rules)
        self.assertIn("Read(/" + str(Path(os.environ["ARCHON_HOME"]) / ".env") + "/**)", rules)
        self.assertTrue((self.repo / rcf.AGENT_SKILL_DIR / "SKILL.md").is_file())
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all"), "")
        self.gates.bench_finish({})
        self.assertFalse((self.repo / ".claude").exists())


class PlanTests(BenchCase):
    def setUp(self):
        super().setUp()
        self.gates.bench_preflight({})

    def test_problems_go_back_to_the_agent_then_a_good_plan_passes(self):
        self.assertEqual(self.gates.bench_plan_start({}), {"plan": True, "round": 1, "brief": "none: this is the first plan"})
        bad = vm_plan(steps=[{"kind": "command", "id": "mark", "params": {"name": "NOT VALID"}, "phase": "before"},
                             {"kind": "command", "id": "nope", "params": {}, "phase": "after"}])
        checked = self.gates.bench_plan_check({"report": json.dumps(bad)})
        self.assertEqual((checked["status"], checked["done"], checked["round"]), ("REWORK", False, 1))
        self.assertTrue(any("param name" in p for p in checked["problems"]))
        self.assertTrue(all("NOT VALID" not in p for p in checked["problems"]))  # problems never hold a value
        started = self.gates.bench_plan_start({})
        self.assertEqual((started["plan"], started["round"]), (True, 2))
        brief = json.loads(started["brief"])
        self.assertEqual(brief["problems"], checked["problems"])
        self.assertTrue(brief["previous_plan"].endswith("plans/1.json"))
        self.assertEqual(self.gates.bench_plan_check({"report": vm_plan()}),
                         {"status": "PASS", "done": True, "round": 2, "problems": []})
        result = self.gates.bench_plan_result({})
        self.assertEqual(result["status"], "PASS")
        batch = (self.gates.artifacts / "batch.txt").read_text(encoding="utf-8")  # the full detail of the ask
        self.assertIn("argv: " + TOUCH + " before-1", batch)
        self.assertIn("VM agent: Read the radio and save the image.", batch)
        self.assertIn("Outputs: read-1.img", batch)
        self.assertIn("Program: Example CPS, version 1.0, radio model Example-1", batch)
        self.assertIn(result["digest"][:16], batch)
        self.assertEqual(self.state.value["stage"], "APPROVAL")
        # The owner's ask: plain text, with the digest, each step in one sentence, and batch.txt as its full detail.
        self.assertLessEqual(len(result["ask"]), ask.LIMIT)
        self.assertIsNone(ask.MARKDOWN.search(result["ask"]))
        self.assertIn("(digest " + result["digest"][:16] + ")", result["ask"])
        self.assertIn("Step 2, VM agent: Read the radio and save the image.", result["ask"])
        self.assertTrue(result["ask"].endswith(" Full detail: run artifact batch.txt"))
        self.assertNotIn("argv", result["ask"])

    def test_the_gate_stops_after_four_plans(self):
        for number in range(1, bench_gates.PLAN_ROUNDS + 1):
            self.assertEqual(self.gates.bench_plan_start({})["round"], number)
            checked = self.gates.bench_plan_check({"report": {"steps": [{"kind": "shell"}]}})
            self.assertEqual(checked["done"], number == bench_gates.PLAN_ROUNDS)
        self.assertEqual(checked["status"], "STOPPED")
        result = self.gates.bench_plan_result({})
        self.assertEqual((result["status"], result["ask"]), ("STOPPED", ""))
        self.assertIn("after 4 plans", result["reason"])

    def test_a_plan_without_steps_stops_at_once(self):
        # The planner returns no steps when a program fact is missing; a rework could only guess it.
        self.gates.bench_plan_start({})
        checked = self.gates.bench_plan_check({"report": {"summary": "The radio model is not named.", "steps": []}})
        self.assertEqual((checked["status"], checked["done"], checked["round"]), ("STOPPED", True, 1))
        self.assertFalse(self.gates.bench_plan_start({})["plan"])
        result = self.gates.bench_plan_result({})
        self.assertEqual((result["status"], result["ask"]), ("STOPPED", ""))
        self.assertIn("after 1 plans", result["reason"])
        saved = self.gates.artifacts / "plans" / "1.json"
        self.assertIn(str(saved), result["reason"])
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8"))["summary"], "The radio model is not named.")

    def test_the_batch_text_marks_optional_outputs(self):
        step = dict(vm_plan()["steps"][1], outputs=["read-1.img", "zones-1.csv"], optional=["zones-1.csv"])
        plan = vm_plan(steps=[vm_plan()["steps"][0], step, vm_plan()["steps"][2]])
        text = bench_gates.batch_text(RUN_ID, plan, bench_policy(), "0" * 64)
        self.assertIn("Outputs: read-1.img, zones-1.csv (optional)", text)
        none = bench_gates.batch_text(RUN_ID, agent_plan(), bench_policy(), "0" * 64)
        self.assertIn("Program: none", none)

    def test_a_long_batch_becomes_a_count_in_the_ask_and_stays_whole_in_batch_txt(self):
        steps = [{"kind": "vm", "program": "Example CPS", "version": "1.0", "model": "Example-1",
                  "text": "Read the channel list number %d of the radio and save it as an image for the analysis. "
                          "Then open the zone editor, export every zone of the radio and save the export." % n,
                  "outputs": ["read-%d.img" % n]} for n in range(1, 11)]  # the policy allows 10 steps
        result = self.planned(vm_plan(steps=steps))
        self.assertEqual(result["status"], "PASS")
        self.assertLessEqual(len(result["ask"]), ask.LIMIT)
        self.assertIn(" 10 steps. Full detail: run artifact batch.txt", result["ask"])
        batch = (self.gates.artifacts / "batch.txt").read_text(encoding="utf-8")
        self.assertIn("10. VM agent: Read the channel list number 10 of the radio", batch)

    def test_a_menu_path_that_looks_like_a_link_reaches_the_owner(self):
        step = dict(vm_plan()["steps"][1], text="Choose [File](Save As) and save the image.")
        result = self.planned(vm_plan(steps=[step]))
        self.assertEqual(result["status"], "PASS")
        self.assertIn("Choose [File] (Save As) and save the image.", result["ask"])
        self.assertIsNone(ask.MARKDOWN.search(result["ask"]), result["ask"])
        batch = (self.gates.artifacts / "batch.txt").read_text(encoding="utf-8")
        self.assertIn("Choose [File](Save As) and save the image.", batch)  # the full detail keeps the agent's text

    def test_a_closing_sentence_is_in_the_ask_and_in_batch_txt(self):
        closing = "This batch is meant to close: UI-0003, UI-0007."
        self.gates.bench_preflight({})
        self.gates.bench_plan_start({})
        self.assertEqual(self.gates.bench_plan_check({"report": vm_plan()})["status"], "PASS")
        result = self.gates.bench_plan_result({"closing": closing})
        self.assertIn(closing, result["ask"])
        batch = (self.gates.artifacts / "batch.txt").read_text(encoding="utf-8")
        self.assertIn("Mark, read, mark again.\n\n" + closing + "\n", batch)  # the full detail keeps the IDs

    def test_a_plan_changed_after_its_check_is_refused(self):
        self.gates.bench_plan_start({})
        self.gates.bench_plan_check({"report": vm_plan()})
        (self.root / "artifacts" / "plan.json").write_text(json.dumps(vm_plan(summary="Other.")), encoding="utf-8")
        with self.assertRaises(ValueError):
            self.gates.bench_plan_result({})

    def test_commands_that_could_outlast_the_gate_nodes_are_refused(self):
        slow = bench_policy(lock_wait_seconds=14400, commands=[
            {"id": "mark", "argv": [TOUCH, "{name}"], "params": {"name": "^[a-z0-9-]{1,40}$"}, "timeout_seconds": 7200}])
        plan = {"steps": [{"kind": "command", "id": "mark", "params": {"name": "a"}, "phase": "before"}]}
        self.assertTrue(any("dispatch allows" in p for p in bench_gates.timing_problems(plan, slow)))
        after = {"steps": [{"kind": "command", "id": "mark", "params": {"name": "a"}, "phase": "after"}] * 3}
        self.assertTrue(any("collect allows" in p for p in bench_gates.timing_problems(after, slow)))
        self.assertEqual(bench_gates.timing_problems(plan, bench_policy()), [])


class DispatchTests(BenchCase):
    def test_a_rejection_runs_nothing_on_the_bench_host(self):
        self.planned()
        before = len(self.stub.calls())
        with patch.object(self.gates, "run_record", return_value=record("reject", "Not now.")):
            result = self.gates.bench_dispatch({"decision": json.dumps({"decision": "reject", "text": "Not now."})})
        self.assertEqual(result, {"approved": False, "vm": False, "job_id": "", "steps_run": 0,
                                  "reason": "The owner rejected the batch"})
        self.assertEqual(len(self.stub.calls()), before)
        self.assertEqual(self.state.value["stage"], "REJECTED")
        final = self.gates.bench_result({})
        self.assertEqual(final["status"], "REJECTED")
        self.assertEqual(([m["name"] for m in final["metrics"]], final["metric_dimensions"]),
                         (["rcf.runs"], [{"workflow": "rcf-bench", "outcome": "rcf-bench/rejected"}]))

    def test_the_answer_must_match_archons_record(self):
        self.planned()
        for answer, found in (({"decision": "approve", "text": ""}, record("reject")),
                              ({"decision": "approve", "text": ""}, record("approve", "other text")),
                              ({"decision": "approve", "text": ""}, {"events": []}),
                              ({"text": ""}, record())):
            with self.subTest(found=found), patch.object(self.gates, "run_record", return_value=found):
                with self.assertRaises(ValueError):
                    self.gates.bench_dispatch({"decision": answer})
        self.assertFalse((self.jobs / ".lock").exists())

    def test_an_approval_takes_the_lock_runs_before_steps_and_writes_the_job(self):
        result = self.dispatched(by={"declared": "owner-a"})
        self.assertEqual(result, {"approved": True, "vm": True, "job_id": RUN_ID[:8] + "-1", "steps_run": 1,
                                  "reason": "Dispatched: the VM job is written"})
        owner = json.loads((self.jobs / ".lock" / "owner.json").read_text(encoding="utf-8"))
        self.assertEqual((owner["run_id"], owner["job_id"], owner["purpose"]), (RUN_ID, RUN_ID[:8] + "-1", "batch"))
        self.assertTrue(Path(self.stub.path("before-1")).exists())  # the before step ran on the bench host
        self.assertFalse(Path(self.stub.path("after-1")).exists())
        job = json.loads((self.job_dir() / "JOB.json").read_text(encoding="utf-8"))
        self.assertEqual((job["approved"], job["approved_by"], job["approved_at"]), (True, "owner-a", "2026-01-02T03:00:00Z"))
        self.assertEqual([s["n"] for s in job["steps"]], [1])  # VM steps only
        self.assertEqual(job["expected"], ["read-1.img"])
        self.assertEqual(job["deadline_at"], "2026-01-02T04:04:05Z")
        self.assertIn("Approved in Archon by owner-a", (self.job_dir() / "SHEET.md").read_text(encoding="utf-8"))
        self.assertTrue(self.artifact("commands/1-mark.log").startswith("$ " + TOUCH + " before-1"))
        approval = json.loads(self.artifact("approval.json"))
        self.assertEqual((approval["decision"], approval["via"], approval["occurrence"]), ("approve", "cli", "occ-1"))
        # JOB.json is written last: the VM agent picks a job by it, and its signature is already there.
        writes = [c["command"] for c in self.stub.calls() if c["ok"] and "partial" in c["command"]]
        self.assertEqual([w.rstrip("'").rsplit("/", 1)[1] for w in writes[-3:]], ["SHEET.md", "JOB.sig", "JOB.json"])
        # A resume returns the same result and runs nothing again.
        calls = len(self.stub.calls())
        self.assertEqual(self.gates.bench_dispatch({"decision": {"decision": "approve", "text": ""}}), result)
        self.assertEqual(len(self.stub.calls()), calls)

    def test_without_a_recorded_name_the_channel_is_the_approver(self):
        self.dispatched()
        job = json.loads((self.job_dir() / "JOB.json").read_text(encoding="utf-8"))
        self.assertEqual(job["approved_by"], "the owner (answered via cli; Archon recorded no name)")

    def test_a_plan_without_vm_steps_writes_no_job(self):
        plan = {"steps": [{"kind": "command", "id": "mark", "params": {"name": "only"}, "phase": "before"}]}
        result = self.dispatched(plan)
        self.assertEqual((result["vm"], result["steps_run"]), (False, 1))
        self.assertFalse(self.job_dir().exists())
        collected = self.gates.bench_collect({})
        self.assertEqual((collected["status"], collected["outputs"]), ("DONE", 0))

    def job_policy(self):
        """A policy with commands that use {job}: one drops a marker file into the run's job folder."""
        commands = bench_policy()["commands"] + [
            {"id": "drop", "argv": [TOUCH, "{job}/{name}"], "params": {"name": "^[a-z0-9-]{1,40}$"}, "timeout_seconds": 30},
            {"id": "look", "argv": ["test", "-f", "{job}/{name}"], "params": {"name": "^[a-z0-9-]{1,40}$"},
             "timeout_seconds": 30}]
        self.write_policy(bench_policy(commands=commands))

    def test_job_is_the_job_folder_made_before_the_before_steps(self):
        self.job_policy()
        plan = vm_plan(steps=[{"kind": "command", "id": "drop", "params": {"name": "src-marker"}, "phase": "before"},
                              {"kind": "vm", "program": "none", "text": "Read the radio and save the image.", "outputs": ["read-1.img"]},
                              {"kind": "command", "id": "look", "params": {"name": "src-marker"}, "phase": "after"}])
        result = self.dispatched(plan)
        self.assertTrue(result["vm"])
        # What the before step put in the folder is still there: the folder was made first, not wiped after.
        self.assertTrue((self.job_dir() / "src-marker").is_file())
        self.assertIn("$ " + TOUCH + " " + str(self.job_dir()) + "/src-marker", self.artifact("commands/1-drop.log"))
        calls = [c["command"] for c in self.stub.calls() if c["ok"]]
        made = [i for i, c in enumerate(calls) if '&& mkdir -- "$1"' in c and c.endswith(str(self.job_dir()))]
        dropped = [i for i, c in enumerate(calls) if "src-marker" in c and TOUCH in c]
        sheet = [i for i, c in enumerate(calls) if "partial" in c and c.rstrip("'").endswith("/SHEET.md")]
        job = [i for i, c in enumerate(calls) if "partial" in c and c.rstrip("'").endswith("/JOB.json")]
        self.assertTrue(made and dropped and sheet and job, calls)
        self.assertLess(made[0], dropped[0])
        self.assertLess(dropped[-1], sheet[0])
        self.assertLess(sheet[0], job[0])
        self.assertEqual(len(made), 1)
        # The after step sees the same folder; collect copies only the job protocol files.
        self.vm_agent_done()
        self.gates.bench_vm_check({})
        self.assertEqual(self.gates.bench_collect({})["status"], "DONE")
        self.assertFalse((self.root / "artifacts" / "job" / "src-marker").exists())
        self.assertTrue((self.root / "artifacts" / "job" / "RESULT.json").is_file())
        self.gates.bench_finish({})
        self.assertFalse(self.job_dir().exists())  # what the commands put there goes with the folder
        self.assertFalse((self.jobs / ".lock").exists())

    def test_a_batch_without_a_vm_step_gets_a_job_folder_when_a_command_uses_job(self):
        self.job_policy()
        plan = {"steps": [{"kind": "command", "id": "drop", "params": {"name": "src-marker"}, "phase": "before"},
                          {"kind": "command", "id": "look", "params": {"name": "src-marker"}, "phase": "after"}]}
        result = self.dispatched(plan)
        self.assertEqual((result["vm"], result["steps_run"]), (False, 1))
        self.assertEqual(sorted(p.name for p in self.job_dir().iterdir()), ["src-marker"])  # no SHEET.md, no JOB.json
        self.assertNotIn("job", self.state.value)
        collected = self.gates.bench_collect({})
        self.assertEqual(collected["status"], "DONE")  # the after step found the marker in the same folder
        self.assertEqual((collected["outputs"], Path(collected["folder"]).name), (0, "commands"))
        self.assertFalse((self.root / "artifacts" / "job" / "src-marker").exists())  # only out/ and the protocol files
        result = self.gates.bench_finish({})
        self.assertIn("job", result["done"])
        self.assertFalse(self.job_dir().exists())
        self.assertFalse((self.jobs / ".lock").exists())
        self.assertFalse(any("/CANCELLED" in (c["command"] or "") for c in self.stub.calls()))
        self.gates.bench_finish({})  # a resumed finish finds nothing left to do

    def test_a_missing_marker_fails_the_after_step_that_uses_job(self):
        self.job_policy()
        plan = {"steps": [{"kind": "command", "id": "look", "params": {"name": "src-marker"}, "phase": "after"}]}
        self.dispatched(plan)
        self.assertEqual(self.gates.bench_collect({})["status"], "FAILED")
        self.gates.bench_finish({})
        self.assertFalse(self.job_dir().exists())

    def test_finish_removes_a_job_folder_after_a_failed_before_step_without_a_vm_step(self):
        self.job_policy()
        plan = {"steps": [{"kind": "command", "id": "drop", "params": {"name": "src-marker"}, "phase": "before"},
                          {"kind": "command", "id": "fail", "params": {}, "phase": "before"}]}
        with self.assertRaises(ValueError):
            self.dispatched(plan)
        self.assertTrue((self.job_dir() / "src-marker").is_file())
        self.gates.bench_finish({})
        self.assertFalse(self.job_dir().exists())
        self.assertFalse((self.jobs / ".lock").exists())

    def test_a_resumed_dispatch_after_a_failed_attempt_starts_with_a_clean_job_folder(self):
        self.job_policy()
        plan = {"steps": [{"kind": "command", "id": "drop", "params": {"name": "src-marker"}, "phase": "before"}]}
        self.dispatched(plan)
        self.gates.bench_finish({})
        (self.job_dir()).mkdir()
        (self.job_dir() / "stale").write_text("old", encoding="utf-8")  # left over from an earlier attempt
        self.state.value.pop("dispatch")
        with patch.object(self.gates, "run_record", return_value=record()):
            self.gates.bench_dispatch({"decision": {"decision": "approve", "text": ""}})
        self.assertEqual(sorted(p.name for p in self.job_dir().iterdir()), ["src-marker"])

    def test_a_batch_without_job_or_vm_step_makes_no_folder(self):
        self.job_policy()
        plan = {"steps": [{"kind": "command", "id": "mark", "params": {"name": "only"}, "phase": "before"}]}
        self.dispatched(plan)
        self.assertFalse(self.job_dir().exists())
        self.assertNotIn("job_folder", self.state.value)
        self.assertFalse(any('&& mkdir -- "$1"' in (c["command"] or "") for c in self.stub.calls()))
        self.assertNotIn("job", self.gates.bench_finish({})["done"])

    def test_the_owner_is_told_what_job_means(self):
        self.job_policy()
        plan = {"steps": [{"kind": "command", "id": "drop", "params": {"name": "src-marker"}, "phase": "before"}]}
        self.planned(plan)
        text = self.artifact("batch.txt")
        self.assertIn("{job}/src-marker", text)
        self.assertIn("{job} is this run's job folder on the bench host.", text)
        self.assertNotIn(str(self.jobs), text)

    def test_a_failed_before_step_fails_dispatch_and_finish_cleans_up(self):
        plan = vm_plan(steps=[{"kind": "command", "id": "fail", "params": {}, "phase": "before"},
                              {"kind": "vm", "program": "none", "text": "Read.", "outputs": []},
                              {"kind": "command", "id": "mark", "params": {"name": "after-1"}, "phase": "after"}])
        with self.assertRaises(ValueError) as caught:
            self.dispatched(plan)
        self.assertIn("Step 1 (fail) exited with 1", str(caught.exception))
        # The job folder is made before the before steps; without JOB.json it is no job for the VM agent.
        self.assertTrue(self.job_dir().is_dir())
        self.assertEqual(sorted(p.name for p in self.job_dir().iterdir()), [])
        self.assertTrue((self.jobs / ".lock").exists())
        self.gates.bench_finish({})
        self.assertTrue(Path(self.stub.path("after-1")).exists())  # the after step cleans up what a before step began
        self.assertFalse(self.job_dir().exists())
        self.assertFalse((self.jobs / ".lock").exists())

    def test_a_lock_of_another_live_run_stops_dispatch(self):
        (self.jobs / ".lock").mkdir()
        (self.jobs / ".lock" / "owner.json").write_text(json.dumps({"run_id": OTHER_RUN}), encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            self.dispatched()
        self.assertIn(OTHER_RUN, str(caught.exception))
        self.assertFalse(self.job_dir().exists())
        self.gates.bench_finish({})  # finish never removes another run's lock
        self.assertTrue((self.jobs / ".lock" / "owner.json").exists())

    def test_a_stale_lock_is_removed_and_recorded(self):
        (self.jobs / ".lock").mkdir()
        (self.jobs / ".lock" / "owner.json").write_text(json.dumps({"run_id": OTHER_RUN}), encoding="utf-8")
        self.live[OTHER_RUN] = False
        self.dispatched()
        self.assertEqual(self.state.value["lock"]["stale_removed"], OTHER_RUN)

    # -- the job of a stale lock (an abandoned run skips finish)
    OLD_JOB = "99999999-1"

    def stale_job(self, job_id=None, run=OTHER_RUN):
        """A lock of another run whose owner file names a job, and that job's folder with a source file in it."""
        lock = self.jobs / ".lock"
        lock.mkdir()
        (lock / "owner.json").write_text(json.dumps({"run_id": run, "job_id": job_id or self.OLD_JOB}), encoding="utf-8")
        folder = self.jobs / (job_id or self.OLD_JOB)
        folder.mkdir()
        (folder / "JOB.json").write_text("{}", encoding="utf-8")
        (folder / "src").mkdir()
        (folder / "src" / "file.c").write_text("x", encoding="utf-8")
        return folder

    def test_the_job_of_a_stale_lock_is_cancelled_removed_and_recorded(self):
        folder = self.stale_job()
        self.live[OTHER_RUN] = False
        written = []
        real = bench_gates.remote.write_file
        with patch.object(bench_gates.remote, "write_file", side_effect=lambda alias, path, data, *a, **k: (
                written.append((path, (folder / "JOB.json").exists())), real(alias, path, data, *a, **k))[1]):
            self.dispatched()
        self.assertEqual(self.state.value["lock"]["stale_removed"], OTHER_RUN)
        self.assertIn((str(folder) + "/CANCELLED", True), written)  # CANCELLED first, while the folder was still there
        self.assertFalse(folder.exists())
        self.assertEqual(self.state.value["bench_job_stale_removed"], [self.OLD_JOB])
        self.assertNotIn("bench_job_stale_refused", self.state.value)
        self.assertTrue(self.job_dir().exists())  # this run's own job is made

    def test_the_job_of_a_live_runs_lock_is_untouched(self):
        folder = self.stale_job()
        with self.assertRaises(ValueError):
            self.dispatched()
        self.assertTrue((folder / "JOB.json").exists())
        self.assertFalse((folder / "CANCELLED").exists())
        self.assertNotIn("bench_job_stale_removed", self.state.value)

    def test_the_job_is_untouched_when_liveness_is_unknown(self):
        folder = self.stale_job()
        self.gates.live = bench_gates.is_live  # the gates' own rule: an answer that is not clear counts as live
        with patch.object(rcf, "run_is_live", side_effect=RuntimeError("archon did not answer")):
            with self.assertRaises(ValueError):
                self.dispatched()
        self.assertTrue((folder / "src" / "file.c").exists())
        self.assertFalse((folder / "CANCELLED").exists())

    def test_a_job_id_that_is_no_job_name_is_refused_and_nothing_is_touched(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep", encoding="utf-8")
        lock = self.jobs / ".lock"
        lock.mkdir()
        (lock / "owner.json").write_text(json.dumps({"run_id": OTHER_RUN, "job_id": "../outside"}), encoding="utf-8")
        self.live[OTHER_RUN] = False
        self.dispatched()
        self.assertEqual(self.state.value["lock"]["stale_removed"], OTHER_RUN)
        self.assertEqual(self.state.value["bench_job_stale_refused"], 1)
        self.assertNotIn("bench_job_stale_removed", self.state.value)
        self.assertEqual((outside / "keep.txt").read_text(encoding="utf-8"), "keep")
        self.assertFalse((outside / "CANCELLED").exists())

    def test_a_stale_lock_without_a_job_cleans_nothing(self):
        (self.jobs / ".lock").mkdir()
        (self.jobs / ".lock" / "owner.json").write_text(json.dumps({"run_id": OTHER_RUN, "job_id": None}), encoding="utf-8")
        self.live[OTHER_RUN] = False
        self.dispatched()
        for key in ("bench_job_stale_removed", "bench_job_stale_failed", "bench_job_stale_refused"):
            self.assertNotIn(key, self.state.value)

    def test_a_stale_lock_whose_job_folder_is_gone_is_fine(self):
        folder = self.stale_job()
        shutil.rmtree(folder)
        self.live[OTHER_RUN] = False
        self.dispatched()
        self.assertNotIn("bench_job_stale_removed", self.state.value)

    def test_the_queue_check_cleans_the_job_of_a_stale_lock_too(self):
        folder = self.stale_job()
        self.live[OTHER_RUN] = False
        self.planned()
        with patch.object(self.gates, "run_record", return_value=record()):
            self.assertEqual(self.gates.bench_queue_check({"decision": dict(APPROVE)})["state"], "ready")
        self.assertFalse(folder.exists())
        self.assertEqual(self.state.value["bench_job_stale_removed"], [self.OLD_JOB])

    # -- job folders of ended runs that nothing cleaned (a failed finish)
    def orphan(self, name="99999999-5", run=OTHER_RUN, **files):
        folder = self.jobs / name
        folder.mkdir()
        (folder / "JOB.json").write_text(json.dumps({"job_id": name, "run_id": run}), encoding="utf-8")
        for file, text in files.items():
            (folder / file.replace("_md", ".md")).write_text(text, encoding="utf-8")
        return folder

    def test_dispatch_removes_the_job_of_an_ended_run_and_records_it(self):
        folder = self.orphan()
        self.live[OTHER_RUN] = False
        self.dispatched()
        self.assertFalse(folder.exists())
        self.assertEqual(self.state.value["bench_job_orphan_removed"], ["99999999-5"])
        self.assertTrue(self.job_dir().exists())  # this run's own job

    def test_the_queue_check_removes_it_too_and_a_finished_job_gets_no_cancelled(self):
        folder = self.orphan(RESULTS_md="x\nDONE\n")
        self.live[OTHER_RUN] = False
        self.planned()
        with patch.object(self.gates, "run_record", return_value=record()):
            self.assertEqual(self.gates.bench_queue_check({"decision": dict(APPROVE)})["state"], "ready")
        self.assertFalse(folder.exists())
        self.assertEqual(self.state.value["bench_job_orphan_removed"], ["99999999-5"])
        self.assertFalse(any("/CANCELLED" in (c["command"] or "") for c in self.stub.calls()))

    def test_the_job_of_a_live_or_unclear_run_is_untouched(self):
        folder = self.orphan()
        self.dispatched()  # live by default
        self.assertTrue((folder / "JOB.json").exists())
        self.assertFalse((folder / "CANCELLED").exists())
        self.assertEqual(self.state.value["bench_job_orphan_refused"], {"live": 1})
        self.assertNotIn("bench_job_orphan_removed", self.state.value)

    def test_a_folder_without_a_matching_job_file_is_refused(self):
        self.live[OTHER_RUN] = False
        (self.jobs / "no-file").mkdir()
        self.orphan("wrong-name", run=OTHER_RUN)
        (self.jobs / "wrong-name" / "JOB.json").write_text(json.dumps({"job_id": "else", "run_id": OTHER_RUN}), encoding="utf-8")
        self.dispatched()
        self.assertTrue((self.jobs / "no-file").is_dir() and (self.jobs / "wrong-name" / "JOB.json").exists())
        self.assertEqual(self.state.value["bench_job_orphan_refused"], {"no_job_file": 1, "mismatch": 1})

    def test_a_remote_failure_of_the_scan_is_recorded_and_the_gate_passes(self):
        folder = self.orphan()
        self.live[OTHER_RUN] = False
        with patch.object(bench_gates.remote, "list_names", side_effect=ValueError("Listing a folder on the bench host failed")):
            self.dispatched()
        self.assertTrue(folder.exists())
        self.assertTrue(self.state.value["bench_job_orphan_scan_failed"])
        self.assertTrue(self.job_dir().exists())

    def test_more_folders_than_the_limit_are_refused_and_nothing_is_touched(self):
        folder = self.orphan()
        self.live[OTHER_RUN] = False
        with patch.object(bench_gates.remote, "QUEUE_LIST_LIMIT", 1):
            self.dispatched()
        self.assertTrue(folder.exists())
        self.assertEqual(self.state.value["bench_job_orphan_refused"], {"limit": 1})

    def test_the_lock_holders_own_job_is_untouched(self):
        self.live[RUN_ID] = False  # even if this run's liveness read as ended
        self.dispatched()
        self.assertTrue(self.job_dir().exists())
        self.assertNotIn("bench_job_orphan_removed", self.state.value)

    def test_the_job_id_rule_is_the_job_folder_rule(self):
        self.assertEqual(bench_gates.remote.JOB_ID.pattern, bench_gates.bench.JOB_ID.pattern)

    def test_liveness_fails_closed(self):
        with patch.object(bench_gates.rcf, "run_is_live", create=True, side_effect=RuntimeError("unknown")):
            self.assertTrue(bench_gates.is_live(OTHER_RUN))
        with patch.object(bench_gates.rcf, "run_is_live", create=True, return_value=False):
            self.assertFalse(bench_gates.is_live(OTHER_RUN))
        with patch.object(bench_gates, "rcf", object()):
            self.assertTrue(bench_gates.is_live(OTHER_RUN))


class CheckoutCase(BenchCase):
    """A policy whose commands use {checkout}, and the project's clone on the bench host one commit behind the run."""
    def setUp(self):
        super().setUp()
        self.checkouts = Path(self.stub.path("checkouts"))
        self.checkouts.mkdir()
        self.env["FACTORY_BENCH_CHECKOUTS"] = str(self.checkouts)
        commands = [{"id": "devices", "argv": [CAT, "{checkout}/devices.txt"], "timeout_seconds": 30},
                    {"id": "stop", "argv": [TOUCH, "after-ran"], "timeout_seconds": 30}]
        self.write_policy(bench_policy(commands=bench_policy()["commands"] + commands,
                                       checkouts_env="FACTORY_BENCH_CHECKOUTS"))
        self.commit("policy")
        self.clone = self.checkouts / rcf.bench_checkout_name(self.repo, {})
        self.git("clone", "-q", str(self.repo), str(self.clone))
        (self.repo / "devices.txt").write_text("only the start commit has this\n", encoding="utf-8")
        self.head = self.commit("devices")

    def commit(self, message):
        self.git("add", "-A")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@localhost", "-c", "commit.gpgsign=false",
                 "commit", "-qm", message)
        return self.git("rev-parse", "HEAD").strip()

    def plan(self):
        return {"steps": [{"kind": "command", "id": "devices", "params": {}, "phase": "before"},
                          {"kind": "command", "id": "stop", "params": {}, "phase": "after"}]}


class CheckoutTests(CheckoutCase):
    def test_a_batch_without_a_sync_step_runs_on_the_start_commit(self):
        self.assertFalse((self.clone / "devices.txt").exists())
        self.assertEqual(self.dispatched(self.plan())["steps_run"], 1)
        self.assertIn("only the start commit has this", self.artifact("commands/1-devices.log"))

    def test_the_clone_is_at_exactly_the_start_commit_and_stays(self):
        self.dispatched(self.plan())
        self.assertEqual(self.clone_head(), self.state.value["context"]["commit"])
        self.assertEqual(self.state.value["checkout"]["commit"], self.head)
        self.assertNotIn(str(self.checkouts), json.dumps(self.state.value) + "".join(self.notices))
        self.gates.bench_collect({})
        self.gates.bench_finish({})
        self.assertTrue((self.clone / "devices.txt").is_file())

    def clone_head(self):
        return (self.clone / ".git" / "HEAD").read_text(encoding="utf-8").strip()  # detached: the commit itself

    def refused_sync(self, reason):
        """A failed sync: dispatch names the reason and the commit, and no bench command ran, also not in finish."""
        with self.assertRaises(ValueError) as caught:
            self.dispatched(self.plan())
        message = str(caught.exception)
        self.assertIn("could not be brought to commit " + self.head[:12] + ": " + reason, message)
        self.assertIn("No bench command ran", message)
        self.assertNotIn(str(self.checkouts), message)
        self.assertFalse(self.job_dir().exists())
        result = self.gates.bench_finish({})
        self.assertNotIn("after steps", result["done"])
        self.assertFalse((self.root / "artifacts" / "commands").exists())
        self.assertFalse(Path(self.stub.path("after-ran")).exists())
        self.assertFalse((self.jobs / ".lock").exists())

    def test_a_failed_sync_stops_the_batch_before_step_1_and_a_resume_syncs_again(self):
        shutil.rmtree(self.clone)
        self.clone.write_text("a file where the clone belongs", encoding="utf-8")
        self.refused_sync("Updating the bench checkout failed")
        self.clone.unlink()
        with patch.object(self.gates, "run_record", return_value=record()):
            again = self.gates.bench_dispatch({"decision": {"decision": "approve", "text": ""}})
        self.assertEqual(again["steps_run"], 1)
        self.assertEqual(self.clone_head(), self.head)

    def test_a_checkout_that_moved_since_the_plan_stops_the_batch(self):
        plan_result = self.gates.bench_plan_result

        def moved(data):
            result = plan_result(data)
            self.git("checkout", "-q", "--detach", "HEAD~1")
            return result
        with patch.object(self.gates, "bench_plan_result", moved):
            self.refused_sync("the checkout is not at the expected commit")

    def test_the_owner_is_told_the_commit_and_what_goes_to_the_bench_host(self):
        owner, batch = self.planned(self.plan())["ask"], self.artifact("batch.txt")
        for text in (owner, batch):
            self.assertIn("this repository at commit " + self.head + ", with its history, to the bench host", text)
            self.assertNotIn(str(self.checkouts), text)
        self.assertIn("{checkout}/devices.txt", batch)
        self.assertIn("{checkout} is this project's clone on the bench host.", batch)
        # A long summary shortens the ask, never the commit.
        self.state.value.clear()
        long = self.planned({**self.plan(), "summary": "A long reason. " * 130})["ask"]
        self.assertIn(self.head, long)

    def test_a_batch_that_does_not_use_the_checkout_syncs_nothing(self):
        plan = {"steps": [{"kind": "command", "id": "mark", "params": {"name": "only"}, "phase": "before"}]}
        owner = self.planned(plan)["ask"]
        self.assertNotIn(self.head, owner + self.artifact("batch.txt"))
        with patch.object(self.gates, "run_record", return_value=record()):
            self.gates.bench_dispatch({"decision": {"decision": "approve", "text": ""}})
        self.assertNotIn("checkout", self.state.value)
        self.assertFalse(any("bundle" in (c["command"] or "") for c in self.stub.calls()))

    def test_the_sync_counts_against_the_dispatch_time(self):
        policy = json.loads((self.repo / ".archon" / "radio-cps-factory.json").read_text(encoding="utf-8"))["bench"]
        room = bench_gates.NODE_TIMEOUT_SECONDS["dispatch"] - rcf.GATE_MARGIN_SECONDS - 30  # devices takes 30
        self.assertEqual(bench_gates.timing_problems(self.plan(), {**policy, "lock_wait_seconds": room - rcf.SYNC_SECONDS}), [])
        problems = bench_gates.timing_problems(self.plan(), {**policy, "lock_wait_seconds": room - rcf.SYNC_SECONDS + 1})
        self.assertIn("the update of the bench checkout", problems[0])

    def test_preflight_names_a_bad_checkouts_variable_and_a_host_that_cannot_sync(self):
        for value in ("", "relative/path"):
            with self.subTest(value):
                self.env["FACTORY_BENCH_CHECKOUTS"] = value
                with self.assertRaisesRegex(ValueError, "FACTORY_BENCH_CHECKOUTS"):
                    self.gates.bench_preflight({})
        blocked = self.checkouts / "file"
        blocked.write_text("x", encoding="utf-8")
        self.env["FACTORY_BENCH_CHECKOUTS"] = str(blocked)
        with self.assertRaisesRegex(ValueError, r"checkouts folder \(FACTORY_BENCH_CHECKOUTS\) is not a writable folder") as caught:
            self.gates.bench_preflight({})
        self.assertNotIn(str(blocked), str(caught.exception))
        self.env["FACTORY_BENCH_CHECKOUTS"] = str(self.checkouts)
        policy = json.loads((self.repo / ".archon" / "radio-cps-factory.json").read_text(encoding="utf-8"))["bench"]
        tools = self.root / "no-git"
        tools.mkdir()
        (tools / "sh").symlink_to("/bin/sh")
        stub_ssh = str(Path(shutil.which("ssh")).parent)
        with patch.dict(os.environ, {"PATH": stub_ssh + os.pathsep + str(tools)}):
            self.assertIn("The bench host has no git; {checkout} needs it", self.gates.remote_problems(policy))


class JobSignatureTests(BenchCase):
    """The gate signs JOB.json and SHEET.md together (docs/bench.md, "Job signing key"); verifies runs the verify
    command of docs/bench-agent.md, "Check the job", with this machine's ssh-keygen."""
    def signed_files(self):
        self.dispatched()
        return {name: (self.job_dir() / name).read_bytes() for name in ("JOB.json", "SHEET.md", "JOB.sig")}

    def verifies(self, files, key=None, signature=None):
        folder = Path(tempfile.mkdtemp(dir=self.root))
        signers, sig, message = folder / "signers", folder / bench.JOB_SIGNATURE, folder / "job.msg"
        signers.write_text(signers_of(key or self.key) + "\n", encoding="ascii")
        if signature is not None or files.get(bench.JOB_SIGNATURE) is not None:
            sig.write_bytes(files[bench.JOB_SIGNATURE] if signature is None else signature)
        message.write_bytes(b"".join(files[name] for name in SIGNED_FILES))
        with open(message, "rb") as stdin:
            done = subprocess.run(verify_argv("ssh-keygen", str(signers), str(sig)), stdin=stdin,
                                  capture_output=True)
        return done.returncode == 0

    def test_a_signed_job_verifies_and_a_changed_sheet_or_job_does_not(self):
        files = self.signed_files()
        self.assertTrue(self.verifies(files))
        self.assertFalse(self.verifies({**files, "SHEET.md": files["SHEET.md"].replace(b"Read the radio", b"Wipe the radio")}))
        self.assertFalse(self.verifies({**files, "JOB.json": files["JOB.json"].replace(b'"approved_by": "', b'"approved_by": "x')}))

    def test_a_missing_signature_does_not_verify(self):
        files = self.signed_files()
        self.assertFalse(self.verifies({**files, bench.JOB_SIGNATURE: None}))

    def test_the_signature_binds_the_folder_name_and_the_deadline(self):
        files = self.signed_files()
        job = json.loads(files["JOB.json"])
        # A job moved to another folder keeps its signed job_id; the VM agent compares it with the folder's name.
        self.assertEqual(job["job_id"], self.job_dir().name)
        self.assertEqual(files["SHEET.md"].split(b"\n", 1)[0], ("# Job " + job["job_id"]).encode())
        # A job past its deadline keeps its signed deadline: wait_seconds after the dispatch.
        self.assertEqual(bench_gates.parse_time(job["deadline_at"]), self.now + timedelta(seconds=3600))
        self.assertEqual(job["run_id"], RUN_ID)

    def test_another_key_or_another_namespace_does_not_verify(self):
        files = self.signed_files()
        other = make_job_key(self.root, "other-key")
        self.assertFalse(self.verifies(files, key=other))
        message = self.root / "message"
        message.write_bytes(files["JOB.json"] + files["SHEET.md"])
        self.assertFalse(self.verifies(files, signature=bench_gates.sign_job(other, message.read_bytes())))
        subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(self.key), "-n", "git", str(message)],
                       check=True, capture_output=True, stdin=subprocess.DEVNULL)
        self.assertFalse(self.verifies(files, signature=(self.root / "message.sig").read_bytes()))

    def test_a_vm_plan_without_the_key_stops_before_the_approval(self):
        del self.env[bench.JOB_KEY_ENV]
        result = self.planned()
        self.assertEqual((result["status"], result["vm_start"], result["ask"]), ("STOPPED", False, ""))
        self.assertIn(bench.JOB_KEY_ENV, result["reason"])
        self.assertEqual(self.state.value["stage"], "STOPPED")

    def test_a_plan_without_a_vm_step_needs_no_key(self):
        del self.env[bench.JOB_KEY_ENV]
        result = self.dispatched({"steps": [{"kind": "command", "id": "mark", "params": {"name": "only"}, "phase": "before"}]})
        self.assertEqual((result["approved"], result["vm"]), (True, False))

    def test_a_broken_key_fails_preflight_without_its_path(self):
        encrypted = self.root / "encrypted"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "a passphrase", "-f", str(encrypted)], check=True)
        no_key = self.root / "no-key"
        no_key.write_text("not a key\n", encoding="utf-8")
        no_key.chmod(0o600)
        readable = self.root / "readable"
        shutil.copy(self.key, readable)
        readable.chmod(0o644)
        link = self.root / "link"
        link.symlink_to(self.key)
        for key in (encrypted, no_key, readable, link, self.root / "missing"):
            with self.subTest(key=key.name):
                self.env[bench.JOB_KEY_ENV] = str(key)
                with self.assertRaises(ValueError) as caught:
                    self.gates.bench_preflight({})
                self.assertIn(bench.JOB_KEY_ENV, str(caught.exception))
                self.assertNotIn(str(self.root), str(caught.exception))

    def test_an_unset_key_passes_preflight(self):
        del self.env[bench.JOB_KEY_ENV]
        self.assertTrue(self.gates.bench_preflight({})["ready"])

    def test_a_key_that_went_away_after_plan_result_fails_dispatch_before_the_bench_host(self):
        self.assertEqual(self.planned()["status"], "PASS")
        self.key.unlink()
        calls = len(self.stub.calls())
        with patch.object(self.gates, "run_record", return_value=record()), self.assertRaises(ValueError) as caught:
            self.gates.bench_dispatch({"decision": {"decision": "approve", "text": ""}})
        self.assertIn(bench.JOB_KEY_ENV, str(caught.exception))
        self.assertEqual(len(self.stub.calls()), calls)  # no lock, no folder, no before step
        self.assertNotIn("started", self.state.value)
        self.assertFalse(Path(self.stub.path("before-1")).exists())


FACTORY = b"factory\x00settings\r\n\xff" + SECRET.encode()


def input_plan(*inputs):
    steps = vm_plan()["steps"]
    return vm_plan(steps=[steps[0], dict(steps[1], inputs=list(inputs)), steps[2]])


class InputCase(BenchCase):
    """A repository with a committed settings file; data() adds a data folder as rcf-analyze has one."""
    def setUp(self):
        super().setUp()
        (self.repo / "defaults").mkdir()
        (self.repo / "defaults" / "factory.dat").write_bytes(FACTORY)
        os.symlink("factory.dat", self.repo / "defaults" / "link.dat")
        self.commit()

    def commit(self):
        self.git("add", "-A")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@localhost", "-c", "commit.gpgsign=false",
                 "commit", "-qm", "inputs")

    def data(self, **files):
        folder = self.root / "data"
        folder.mkdir()
        for name, content in files.items():
            (folder / (name + ".bin")).write_bytes(content)
        os.symlink("sample.bin", folder / "alias.bin")
        manifest = analyze.build_manifest(folder)
        self.gates.data = lambda: (folder, manifest)
        return folder

    def checked(self, *inputs):
        self.gates.bench_preflight({})
        self.gates.bench_plan_start({})
        return self.gates.bench_plan_check({"report": input_plan(*inputs)})

    def approved_dispatch(self):
        with patch.object(self.gates, "run_record", return_value=record()):
            return self.gates.bench_dispatch({"decision": APPROVE})


class InputPlanTests(InputCase):
    def assertRefused(self, path, why):
        checked = self.checked(path)
        self.assertEqual(checked["status"], "REWORK")
        self.assertTrue(any(why in p for p in checked["problems"]), checked["problems"])

    def test_a_repository_input_is_the_committed_content_and_the_owner_sees_its_hash(self):
        (self.repo / "defaults" / "factory.dat").write_bytes(b"changed after the commit")
        self.assertEqual(self.checked("defaults/factory.dat")["status"], "PASS")
        digest = hashlib.sha256(FACTORY).hexdigest()
        expected = [{"path": "defaults/factory.dat", "root": "repository", "name": "factory.dat", "sha256": digest,
                     "bytes": len(FACTORY)}]
        self.assertEqual(self.state.value["planning"]["inputs"], expected)
        self.gates.bench_plan_result({})
        batch = (self.gates.artifacts / "batch.txt").read_text(encoding="utf-8")
        self.assertIn(digest, batch)
        self.assertIn("defaults/factory.dat", batch)
        self.assertNotIn(SECRET, batch)

    def test_what_the_repository_does_not_hold_as_a_file_is_refused(self):
        (self.repo / "untracked.dat").write_bytes(b"x")
        for path, why in (("untracked.dat", "the run has no data folder"), ("defaults/none.dat", "not tracked"),
                          ("defaults/link.dat", "symbolic link"), ("defaults", "is not a file"),
                          ("../repo/defaults/factory.dat", "relative path")):
            with self.subTest(path=path):
                self.assertRefused(path, why)
                self.state.value.pop("planning")

    def test_the_sizes_of_one_input_and_of_all_are_bounded(self):
        with patch.object(bench, "INPUT_MAX_BYTES", len(FACTORY) - 1):
            self.assertRefused("defaults/factory.dat", "is larger than")
        self.state.value.pop("planning")
        with patch.object(bench, "INPUTS_MAX_BYTES", len(FACTORY) - 1):
            self.assertRefused("defaults/factory.dat", "together")

    def test_an_unreadable_data_file_is_a_problem_that_names_no_machine_path(self):
        folder = self.data(sample=b"data bytes")
        (folder / "sample.bin").chmod(0)
        checked = self.checked("sample.bin")
        self.assertEqual(checked["status"], "REWORK")
        self.assertNotIn(str(self.root), " ".join(checked["problems"]))

    def test_a_data_file_of_the_manifest_passes(self):
        self.data(sample=b"data bytes")
        self.assertEqual(self.checked("sample.bin", "defaults/factory.dat")["status"], "PASS")
        self.assertEqual([i["root"] for i in self.state.value["planning"]["inputs"]], ["data", "repository"])

    def test_a_data_link_a_changed_file_and_an_unlisted_file_are_refused(self):
        folder = self.data(sample=b"data bytes", changed=b"before")
        (folder / "changed.bin").write_bytes(b"after")
        (folder / "late.bin").write_bytes(b"not in the manifest")
        for path, why in (("alias.bin", "symbolic link"), ("changed.bin", "changed since"),
                          ("late.bin", "neither in the data folder's manifest")):
            with self.subTest(path=path):
                self.assertRefused(path, why)
                self.state.value.pop("planning")

    def test_a_path_in_both_roots_is_refused(self):
        (self.repo / "sample.bin").write_bytes(b"x")
        self.commit()
        self.data(sample=b"data bytes")
        self.assertRefused("sample.bin", "in both")

    def test_the_copies_count_against_the_dispatch_time(self):
        full = bench_policy(lock_wait_seconds=14400, commands=[
            {"id": "mark", "argv": [TOUCH, "{name}"], "params": {"name": "^[a-z0-9-]{1,40}$"},
             "timeout_seconds": 21600 - 14400 - rcf.GATE_MARGIN_SECONDS - 100}])
        self.assertEqual(bench_gates.timing_problems(input_plan(), full), [])
        self.assertTrue(bench_gates.timing_problems(input_plan("a.dat"), full))


class InputDispatchTests(InputCase):
    def planned_with(self, *inputs):
        self.assertEqual(self.checked(*inputs)["status"], "PASS")
        self.gates.bench_plan_result({})

    def test_dispatch_writes_each_input_before_the_signed_job_and_collect_leaves_in_alone(self):
        folder = self.data(sample=b"data bytes " + SECRET.encode())
        self.planned_with("defaults/factory.dat", "sample.bin")
        self.approved_dispatch()
        job = json.loads((self.job_dir() / "JOB.json").read_text(encoding="utf-8"))
        for item, content in zip(job["inputs"], (FACTORY, (folder / "sample.bin").read_bytes())):
            copy = (self.job_dir() / "in" / item["name"]).read_bytes()
            self.assertEqual((copy, item["sha256"], item["bytes"]),
                             (content, hashlib.sha256(content).hexdigest(), len(content)))
        writes = [c["command"] for c in self.stub.calls() if ".partial" in (c["command"] or "")]
        order = [name for call in writes for name in ("in/factory.dat", "in/sample.bin", "SHEET.md", "JOB.sig", "JOB.json")
                 if call.endswith("/" + name)]
        self.assertEqual(order, ["in/factory.dat", "in/sample.bin", "SHEET.md", "JOB.sig", "JOB.json"])
        files = {name: (self.job_dir() / name).read_bytes() for name in ("JOB.json", "SHEET.md", "JOB.sig")}
        self.assertTrue(JobSignatureTests.verifies(self, files))
        self.assertNotIn("sample.bin", "".join(self.notices))
        self.vm_agent_done()
        self.gates.bench_vm_check({})
        self.assertEqual(self.gates.bench_collect({})["status"], "DONE")
        self.assertFalse((self.root / "artifacts" / "job" / "in").exists())
        self.gates.bench_finish({})
        self.assertFalse(self.job_dir().exists())

    def test_a_commit_after_the_run_started_does_not_change_a_repository_input(self):
        self.gates.bench_preflight({})
        self.git("rm", "-q", "defaults/factory.dat")
        self.commit()
        self.gates.bench_plan_start({})
        self.assertEqual(self.gates.bench_plan_check({"report": input_plan("defaults/factory.dat")})["status"], "PASS")
        self.gates.bench_plan_result({})
        self.approved_dispatch()
        self.assertEqual((self.job_dir() / "in" / "factory.dat").read_bytes(), FACTORY)

    def test_an_input_changed_after_the_approval_stops_dispatch_before_the_bench(self):
        folder = self.data(sample=b"approved")
        self.planned_with("sample.bin")
        (folder / "sample.bin").write_bytes(b"another!")
        with self.assertRaisesRegex(ValueError, "changed since the owner approved"):
            self.approved_dispatch()
        self.assertFalse(self.job_dir().exists())
        self.assertFalse((self.jobs / ".lock").exists())

    def test_a_copy_that_does_not_match_leaves_no_ready_job(self):
        self.planned_with("defaults/factory.dat")
        real = bench_gates.remote.read_file

        def read(alias, path, limit, **kwargs):
            return b"torn" if "/in/" in path else real(alias, path, limit, **kwargs)
        with patch.object(bench_gates.remote, "read_file", side_effect=read), \
                self.assertRaisesRegex(ValueError, "does not match its hash"):
            self.approved_dispatch()
        self.assertFalse((self.job_dir() / "JOB.json").exists())
        self.gates.bench_finish({})
        self.assertFalse(self.job_dir().exists())

    def test_an_in_folder_of_a_before_step_stops_dispatch(self):
        self.planned_with("defaults/factory.dat")

        def before(plan, phase, job_id):
            (self.job_dir() / "in").mkdir()
            return []
        with patch.object(self.gates, "run_steps", side_effect=before), \
                self.assertRaisesRegex(ValueError, "before step wrote"):
            self.approved_dispatch()
        self.assertEqual(list((self.job_dir() / "in").iterdir()), [])
        self.assertFalse((self.job_dir() / "JOB.json").exists())


class CheckTheJobDocTests(unittest.TestCase):
    """docs/bench-agent.md shows the VM agent the check for Windows. It must run the command the tests run."""
    def block(self):
        text = (HERE.parent / "docs" / "bench-agent.md").read_text(encoding="utf-8")
        section = text.split("\n## Check the job\n", 1)[1].split("\n## ", 1)[0]
        return [line.strip() for line in section.split("```bat\n", 1)[1].split("```", 1)[0].splitlines() if line.strip()]

    def test_the_documented_verify_is_the_tested_one(self):
        copy, verify = [line.replace("<instruction folder>", "C:\\bench").replace("<name>", "abcdef01-1").replace("<your id>", "cli")
                        for line in self.block()]
        folder = "C:\\work\\signed\\cli\\abcdef01-1\\"
        argv, stdin = verify.removeprefix('cmd /d /c "').removesuffix('"').split(" < ")
        self.assertEqual(stdin, folder + "job.msg")
        self.assertEqual(argv.split(" "), verify_argv("C:\\Windows\\System32\\OpenSSH\\ssh-keygen.exe",
                                                            "C:\\bench\\rcf-bench-job.allowed_signers",
                                                            folder + bench.JOB_SIGNATURE))
        self.assertEqual(copy, 'cmd /d /c "copy /b /y ' + "+".join(folder + name for name in SIGNED_FILES)
                         + " " + folder + 'job.msg >nul"')

    def test_the_documented_allowed_signers_line_is_the_tested_one(self):
        text = (HERE.parent / "docs" / "bench.md").read_text(encoding="utf-8")
        self.assertIn("printf '" + allowed_signers_line("%s") + "\\n'", text)


class QueueTests(BenchCase):
    """The bench queue (docs/bench.md, "The bench queue"): tickets in <jobs>/.queue, the lock taken by the oldest."""
    def setUp(self):
        super().setUp()
        self.planned()
        self.runs = 0
        self.answer = {"decision": "approve", "text": ""}

    def restart(self, **bench):
        """A new run state under another bench policy, planned again."""
        self.state.revision, self.state.value = 0, {}
        self.write_policy(bench_policy(**bench))
        self.planned()

    def check(self, gates=None):
        def counted(*args, **kwargs):
            self.runs += 1
            return record()
        with patch.object(gates or self.gates, "run_record", side_effect=counted):
            return (gates or self.gates).bench_queue_check({"decision": self.answer})

    @property
    def queue_dir(self):
        return self.jobs / ".queue"

    def tickets(self):
        return sorted(p.name for p in self.queue_dir.iterdir()) if self.queue_dir.exists() else []

    def ticket(self, run_id, seconds_before=10):
        name = bench_gates.remote.ticket_name(NOW - timedelta(seconds=seconds_before), run_id)
        self.queue_dir.mkdir(exist_ok=True)
        (self.queue_dir / name).write_text("{}", encoding="utf-8")
        return name

    def lock_owner(self):
        path = self.jobs / ".lock" / "owner.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def hold(self, run_id=OTHER_RUN, purpose="batch"):
        (self.jobs / ".lock").mkdir()
        (self.jobs / ".lock" / "owner.json").write_text(json.dumps({"run_id": run_id, "purpose": purpose}), encoding="utf-8")

    def test_the_first_call_writes_one_ticket_and_a_resume_writes_none(self):
        self.hold()
        first = self.check()
        self.assertEqual((first["state"], first["waiting"], first["position"]), ("queued", True, 0))
        name = self.state.value["queue"]["ticket"]
        self.assertEqual(self.tickets(), [name])
        self.assertEqual(name, bench_gates.remote.ticket_name(NOW, RUN_ID))
        content = json.loads((self.queue_dir / name).read_text(encoding="utf-8"))
        self.assertEqual(content, {"created_at": "2026-01-02T03:04:05Z", "run_id": RUN_ID})
        self.now = NOW + timedelta(seconds=60)  # a resume, later: the same ticket, no second one, no second approval check
        self.check()
        self.assertEqual(self.tickets(), [name])
        self.assertEqual(self.runs, 1)
        self.assertEqual(self.state.value["queue"]["checks"], 2)

    def test_the_oldest_ticket_with_a_free_lock_takes_the_lock_and_drops_its_ticket(self):
        result = self.check()
        self.assertEqual(result, {"state": "ready", "waiting": False, "position": 0, "next_at": "",
                                  "reason": "This run is the oldest in the queue and took the bench lock"})
        self.assertEqual(self.tickets(), [])
        owner = self.lock_owner()
        self.assertEqual((owner["run_id"], owner["purpose"], owner["job_id"]), (RUN_ID, "batch", None))
        self.assertEqual(self.state.value["queue"]["state"], "ready")
        self.assertTrue(self.state.value["queue"]["ticket_removed"])
        calls = len(self.stub.calls())
        self.assertEqual(self.check()["state"], "ready")  # a resume of the finished loop asks nobody
        self.assertEqual(len(self.stub.calls()), calls)
        # dispatch takes the lock again as its holder, without waiting, and the run goes on as before
        with patch.object(self.gates, "run_record", return_value=record()):
            done = self.gates.bench_dispatch({"decision": self.answer})
        self.assertTrue(done["vm"])
        self.assertEqual(self.lock_owner()["job_id"], RUN_ID[:8] + "-1")
        self.gates.bench_finish({})
        self.assertFalse((self.jobs / ".lock").exists())

    def test_an_older_live_ticket_keeps_this_run_waiting_and_the_lock_free(self):
        self.ticket(OTHER_RUN)
        self.ticket("77777777-0000-0000-0000-000000000000", seconds_before=5)
        result = self.check()
        self.assertEqual((result["state"], result["waiting"], result["position"]), ("queued", True, 2))
        self.assertEqual(result["next_at"], "2026-01-02T03:05:05Z")  # poll_seconds (60 in this policy) later
        self.assertIsNone(self.lock_owner())
        self.assertEqual(len(self.tickets()), 3)
        self.assertEqual(self.state.value["queue"]["position"], 2)

    def test_a_later_arrival_does_not_hold_this_run_back(self):
        self.ticket(OTHER_RUN, seconds_before=-10)
        self.assertEqual(self.check()["state"], "ready")
        self.assertEqual(len(self.tickets()), 1)  # the later ticket stays for its run

    def test_the_ticket_of_an_ended_run_is_removed(self):
        stale = self.ticket(OTHER_RUN)
        self.live[OTHER_RUN] = False
        self.assertEqual(self.check()["state"], "ready")
        self.assertNotIn(stale, self.tickets())
        self.assertEqual(self.tickets(), [])

    def test_the_ticket_of_a_run_of_unknown_state_stays(self):
        kept = self.ticket(OTHER_RUN)
        self.gates.live = bench_gates.is_live
        with patch.object(bench_gates.rcf, "run_is_live", create=True, side_effect=RuntimeError("unknown")):
            result = self.check()
        self.assertEqual((result["state"], result["position"]), ("queued", 1))
        self.assertIn(kept, self.tickets())
        self.assertIsNone(self.lock_owner())

    def test_a_lock_held_by_a_radio_check_without_a_ticket_keeps_the_run_waiting(self):
        self.hold(purpose="radio-check")
        result = self.check()
        self.assertEqual((result["state"], result["waiting"], result["position"]), ("queued", True, 0))
        self.assertEqual(self.lock_owner()["run_id"], OTHER_RUN)
        self.assertEqual(len(self.tickets()), 1)
        self.gates.notice = lambda key, text, **labels: self.notices.append(text)
        (self.jobs / ".lock" / "owner.json").unlink()
        (self.jobs / ".lock").rmdir()  # the radio check ends
        self.assertEqual(self.check()["state"], "ready")
        self.assertEqual(self.lock_owner()["run_id"], RUN_ID)

    def test_the_lock_of_an_ended_run_is_removed_as_before(self):
        self.hold()
        self.live[OTHER_RUN] = False
        self.assertEqual(self.check()["state"], "ready")
        self.assertEqual(self.state.value["queue_stale_removed"], OTHER_RUN)

    def test_names_that_are_not_tickets_are_ignored(self):
        self.queue_dir.mkdir()
        for name in ("README", ".hidden.json", "garbage.json", "20260102T030405Z-run.json", "20260102T030405123456Z-run.txt",
                     "20260102T030405123456Z-.json", ".20260102T030405123456Z-" + OTHER_RUN + ".json.partial"):
            (self.queue_dir / name).write_text("x", encoding="utf-8")
        self.assertEqual(self.check()["state"], "ready")
        self.assertEqual(len(self.tickets()), 7)  # none of them was touched

    def test_the_queue_limit_fails_the_check_and_removes_the_own_ticket(self):
        self.restart(queue_wait_seconds=120)
        self.hold()
        self.assertEqual(self.check()["state"], "queued")
        self.now = NOW + timedelta(seconds=119)
        result = self.check()
        self.assertEqual(result["next_at"], "2026-01-02T03:06:05Z")  # never later than the limit
        self.assertEqual(len(self.tickets()), 1)
        self.now = NOW + timedelta(seconds=120)
        with self.assertRaises(ValueError) as caught:
            self.check()
        self.assertIn(OTHER_RUN, str(caught.exception))
        self.assertIn("queue_wait_seconds", str(caught.exception))
        self.assertIn("120", str(caught.exception))
        self.assertEqual(self.tickets(), [])
        self.assertEqual(self.lock_owner()["run_id"], OTHER_RUN)  # the lock of another run is never touched
        self.assertEqual(self.state.value["queue"]["state"], "expired")

    def test_the_queue_limit_names_the_lock_holder_when_older_tickets_wait_too(self):
        self.restart(queue_wait_seconds=60)
        self.hold()
        self.ticket("77777777-0000-0000-0000-000000000000")
        self.check()
        self.now = NOW + timedelta(seconds=60)
        with self.assertRaises(ValueError) as caught:
            self.check()
        self.assertIn(OTHER_RUN, str(caught.exception))
        self.assertEqual(self.tickets(), [bench_gates.remote.ticket_name(NOW - timedelta(seconds=10), "77777777-0000-0000-0000-000000000000")])

    def test_a_limit_without_a_holder_says_the_lock_was_not_free(self):
        self.restart(queue_wait_seconds=60)
        self.ticket(OTHER_RUN)
        self.check()
        self.now = NOW + timedelta(seconds=60)
        with self.assertRaises(ValueError) as caught:
            self.check()
        self.assertIn("the bench lock was not free in turn", str(caught.exception))

    def test_an_unreachable_bench_host_waits_until_the_limit(self):
        self.restart(queue_wait_seconds=60)
        self.stub.set_mode("fail")
        result = self.check()
        self.assertEqual((result["state"], result["waiting"]), ("unreachable", True))
        self.assertNotIn(self.stub.alias, json.dumps(result))
        self.stub.set_mode("ok")
        self.assertEqual(self.check()["state"], "ready")  # the same ticket name, written now
        self.assertEqual(self.tickets(), [])
        self.state.value.pop("queue")
        self.stub.set_mode("fail")
        self.check()
        self.now = NOW + timedelta(seconds=60)
        with self.assertRaises(ValueError) as caught:
            self.check()
        self.assertIn("queue_wait_seconds", str(caught.exception))

    def test_a_missing_own_ticket_is_written_again_under_the_same_name(self):
        self.hold()
        self.check()
        name = self.state.value["queue"]["ticket"]
        (self.queue_dir / name).unlink()
        self.check()
        self.assertEqual(self.tickets(), [name])

    def test_a_rejection_takes_no_place_in_the_queue(self):
        self.answer = {"decision": "reject", "text": ""}
        with patch.object(self.gates, "run_record", return_value=record("reject")):
            with self.assertRaises(ValueError):
                self.gates.bench_queue_check({"decision": self.answer})
        self.assertFalse(self.queue_dir.exists())
        self.assertNotIn("queue", self.state.value)

    def test_the_answer_must_match_archons_record(self):
        with patch.object(self.gates, "run_record", return_value=record("reject")):
            with self.assertRaises(ValueError):
                self.gates.bench_queue_check({"decision": self.answer})
        self.assertFalse(self.queue_dir.exists())

    def test_notices_come_on_the_first_check_and_when_the_position_changes_with_counts_only(self):
        self.notices.clear()
        self.hold()
        other = self.ticket(OTHER_RUN)
        gates = self.gates
        sent = []
        gates.notice = lambda key, text, **labels: sent.append((key, text))
        self.check()
        self.check()
        self.assertEqual(sent, [("queue-1", "Bench batch queued: 1 runs ahead")])
        (self.queue_dir / other).unlink()
        self.check()
        self.assertEqual([k for k, _ in sent], ["queue-1", "queue-0"])
        for _, text in sent:
            self.assertNotIn(OTHER_RUN, text)

    def test_finish_removes_a_leftover_ticket_and_keeps_the_lock_of_another_run(self):
        self.hold()
        self.check()
        self.assertEqual(len(self.tickets()), 1)
        result = self.gates.bench_finish({})
        self.assertIn("ticket", result["done"])
        self.assertEqual(self.tickets(), [])
        self.assertEqual(self.lock_owner()["run_id"], OTHER_RUN)
        self.gates.bench_finish({})  # a resumed finish finds nothing left to do

    def test_finish_releases_a_lock_taken_in_the_queue_before_dispatch_started(self):
        self.assertEqual(self.check()["state"], "ready")
        self.assertEqual(self.lock_owner()["run_id"], RUN_ID)
        result = self.gates.bench_finish({})
        self.assertIn("lock", result["done"])
        self.assertNotIn("after steps", result["done"])  # no before step ran
        self.assertFalse((self.jobs / ".lock").exists())

    def test_a_failed_vm_start_after_the_queue_lock_is_cleaned_up_by_finish(self):
        # The queue comes before vm-start: the run holds the lock while the VM starts. A failed start must not keep it.
        self.hold(OTHER_RUN)
        self.ticket(OTHER_RUN, 20)
        self.assertEqual(self.check()["state"], "queued")
        (self.jobs / ".lock" / "owner.json").unlink()
        (self.jobs / ".lock").rmdir()
        self.live[OTHER_RUN] = False
        self.assertEqual(self.check()["state"], "ready")
        self.assertEqual(self.lock_owner()["run_id"], RUN_ID)
        self.assertEqual(self.tickets(), [])
        # vm-start fails, so dispatch never starts.
        self.assertNotIn("started", self.state.value)
        result = self.gates.bench_finish({})
        self.assertEqual(result["errors"], [])
        self.assertIn("lock", result["done"])
        self.assertNotIn("after steps", result["done"])
        self.assertNotIn("job", result["done"])
        self.assertFalse((self.jobs / ".lock").exists())
        self.assertEqual(self.gates.bench_result({})["status"], "INCOMPLETE")

    def test_finish_fails_when_the_ticket_cannot_be_removed_and_names_no_host(self):
        self.hold()
        self.check()
        self.stub.set_mode("fail")
        with self.assertRaises(ValueError) as caught:
            self.gates.bench_finish({})
        self.assertIn("ticket", str(caught.exception))
        self.assertNotIn(self.stub.alias, str(caught.exception))

    def test_an_expired_queue_wait_leaves_nothing_for_finish_to_do(self):
        self.restart(queue_wait_seconds=60)
        self.hold()
        self.check()
        self.now = NOW + timedelta(seconds=60)
        with self.assertRaises(ValueError):
            self.check()
        result = self.gates.bench_finish({})
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.lock_owner()["run_id"], OTHER_RUN)

    def test_a_wait_the_loop_cannot_hold_is_refused_at_preflight(self):
        self.state.revision, self.state.value = 0, {}
        self.write_policy(bench_policy(queue_wait_seconds=604800, poll_seconds=10))
        with self.assertRaises(ValueError) as caught:
            self.gates.bench_preflight({})
        self.assertIn("queue checks", str(caught.exception))
        self.assertIn(str(bench_gates.QUEUE_ITERATIONS), str(caught.exception))
        self.restart(queue_wait_seconds=86400, poll_seconds=10)  # 8642 checks fit

    def test_the_queue_loop_bound_is_the_vm_loop_bound(self):
        self.assertEqual(bench_gates.QUEUE_ITERATIONS, bench_gates.VM_WAIT_ITERATIONS)


class VmCheckTests(BenchCase):
    def setUp(self):
        super().setUp()
        self.dispatched()

    def check(self):
        return self.gates.bench_vm_check({})

    def test_states_follow_the_job_files(self):
        first = self.check()
        self.assertEqual((first["state"], first["waiting"], first["next_at"]), ("waiting", True, "2026-01-02T03:05:05Z"))
        (self.job_dir() / "CLAIMED").write_text("vm-agent\n", encoding="utf-8")
        self.assertEqual((self.check()["state"]), "claimed")
        (self.job_dir() / "RESULTS.md").write_text(SECRET + "\nDONE\n", encoding="utf-8")
        done = self.check()
        self.assertEqual((done["state"], done["waiting"]), ("done", False))
        self.assertNotIn(SECRET, json.dumps(done) + json.dumps(self.state.value) + "".join(self.notices))
        self.assertEqual(self.state.value["vm"]["checks"], 3)

    def test_failed(self):
        (self.job_dir() / "FAILED").write_text(SECRET, encoding="utf-8")
        result = self.check()
        self.assertEqual((result["state"], result["waiting"]), ("failed", False))
        self.assertNotIn(SECRET, json.dumps(result))

    def test_the_deadline_ends_the_wait(self):
        self.now = NOW + timedelta(seconds=3590)
        self.assertEqual(self.check()["next_at"], "2026-01-02T04:04:05Z")  # never later than the deadline
        self.now = NOW + timedelta(seconds=3600)
        result = self.check()
        self.assertEqual((result["state"], result["waiting"]), ("expired", False))

    def test_an_unreachable_host_waits_until_the_deadline(self):
        self.stub.set_mode("fail")
        result = self.check()
        self.assertEqual((result["state"], result["waiting"]), ("unreachable", True))
        self.now = NOW + timedelta(seconds=4000)
        self.assertEqual(self.check()["state"], "expired")

    def test_a_status_file_that_is_not_a_file_fails_the_job(self):
        (self.job_dir() / "FAILED").mkdir()
        self.assertEqual(self.check()["state"], "failed")


class CollectAndFinishTests(BenchCase):
    def setUp(self):
        super().setUp()
        self.dispatched()

    def test_a_done_job_is_collected_verified_and_cleaned_up(self):
        self.vm_agent_done()
        self.gates.bench_vm_check({})
        result = self.gates.bench_collect({})
        self.assertEqual((result["status"], result["outputs"]), ("DONE", 1))
        self.assertTrue(Path(result["folder"], "read-1.img").is_file())
        self.assertTrue(Path(self.stub.path("after-1")).exists())
        self.assertNotIn(SECRET, json.dumps(result) + json.dumps(self.state.value) + "".join(self.notices))
        self.gates.bench_finish({})
        self.assertFalse(self.job_dir().exists())
        self.assertFalse((self.jobs / ".lock").exists())
        self.assertFalse(any("partial" in (c["command"] or "") and "/CANCELLED" in c["command"] for c in self.stub.calls()))
        self.gates.bench_finish({})  # a resumed finish finds nothing left to do
        analysis = {"summary": "The image holds one block.", "open_questions": [],
                    "findings": [{"statement": "One block.", "evidence": ["read-1.img"], "confidence": "C"}]}
        final = self.gates.bench_result({"analysis": json.dumps(analysis)})
        self.assertEqual((final["ok"], final["status"]), (True, "DONE"))
        self.assertIn("- [C] One block. (read-1.img)", self.artifact("report.md"))

    def test_outputs_that_do_not_match_fail_the_batch(self):
        self.vm_agent_done(listed={"name": "read-1.img", "sha256": "0" * 64, "bytes": 3})
        self.gates.bench_vm_check({})
        result = self.gates.bench_collect({})
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("1 problems", result["reason"])
        self.assertIn("read-1.img has", self.artifact("collect.json"))
        self.assertFalse(self.gates.bench_result({"analysis": None})["ok"])

    def test_an_expired_job_is_cancelled_copied_and_removed(self):
        (self.job_dir() / "CLAIMED").write_text("vm-agent\n", encoding="utf-8")
        self.now = NOW + timedelta(seconds=3601)
        self.assertEqual(self.gates.bench_vm_check({})["state"], "expired")
        result = self.gates.bench_collect({})
        self.assertEqual(result["status"], "EXPIRED")
        self.assertTrue(Path(self.stub.path("after-1")).exists())  # after steps run also for an expired job
        self.gates.bench_finish({})
        self.assertTrue(any("partial" in (c["command"] or "") and "/CANCELLED" in c["command"] for c in self.stub.calls()))
        self.assertTrue((self.root / "artifacts" / "job" / "CLAIMED").is_file())
        self.assertFalse(self.job_dir().exists())
        self.assertFalse((self.jobs / ".lock").exists())
        self.assertEqual(self.gates.bench_result({})["status"], "EXPIRED")

    def test_a_failed_job_is_failed(self):
        (self.job_dir() / "FAILED").write_text("The software did not start.", encoding="utf-8")
        self.gates.bench_vm_check({})
        result = self.gates.bench_collect({})
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("ended failed", result["reason"])

    def test_finish_runs_the_after_steps_once_when_collect_did_not(self):
        self.gates.bench_finish({})
        self.assertTrue(Path(self.stub.path("after-1")).exists())
        os.remove(self.stub.path("after-1"))
        self.gates.bench_finish({})
        self.assertFalse(Path(self.stub.path("after-1")).exists())

    def test_finish_fails_when_the_bench_host_is_gone_and_names_no_host(self):
        self.stub.set_mode("fail")
        with self.assertRaises(ValueError) as caught:
            self.gates.bench_finish({})
        self.assertIn("Check the jobs folder and the bench lock by hand", str(caught.exception))
        self.assertNotIn(self.stub.alias, str(caught.exception))
        self.assertNotIn(str(self.jobs), str(caught.exception))

    def test_a_resumed_dispatch_after_a_failed_attempt_starts_clean(self):
        self.gates.bench_finish({})  # the first attempt's job and lock are gone
        self.state.value.pop("dispatch")
        with patch.object(self.gates, "run_record", return_value=record()):
            again = self.gates.bench_dispatch({"decision": {"decision": "approve", "text": ""}})
        self.assertTrue(again["vm"])
        self.assertEqual(self.state.value["attempt"], 2)
        self.assertTrue((self.job_dir() / "JOB.json").is_file())
        self.assertTrue((self.jobs / ".lock").exists())


class ResultTests(BenchCase):
    def test_a_stopped_plan_and_a_failed_node(self):
        self.gates.bench_preflight({})
        self.state.value.update(stage="STOPPED", stopped="no plan")
        self.assertEqual(self.gates.bench_result({})["status"], "STOPPED")
        with patch.object(bench_gates.rcf, "failed_nodes", return_value=[{"node_id": "dispatch", "error": "boom"}]):
            with self.assertRaises(ValueError) as caught:
                self.gates.bench_result({})
        self.assertIn("Node dispatch failed", str(caught.exception))
        with patch.object(bench_gates.rcf, "failed_nodes", return_value=[{"node_id": "dispatch", "error": "boom"}]), \
                patch.dict(os.environ, {rcf.APP_ID_ENV: "123", rcf.APP_KEY_ENVS[0]: "invented-key"}), \
                self.assertRaises(ValueError) as app:
            self.gates.bench_result({})
        self.assertIn("/api/workflows/runs/" + self.gates.run_id + "/resume", str(app.exception))
        self.assertNotIn("archon workflow resume", str(app.exception))

    def test_no_analysis_is_no_result(self):
        self.dispatched(plan={"steps": [{"kind": "command", "id": "mark", "params": {"name": "x"}, "phase": "before"}]})
        self.gates.bench_collect({})
        self.assertEqual(self.gates.bench_result({"analysis": None})["status"], "UNANALYSED")


class NoticeTests(BenchCase):
    def test_notices_carry_states_and_counts_only(self):
        sent = []

        def execute(argv, cwd, timeout=300, **kwargs):
            if "notice" in argv:
                sent.append(argv)
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        self.gates = bench_gates.BenchGates(cwd=self.repo, artifacts=self.root / "artifacts", run_id=RUN_ID,
                                            state=self.state, archon=["archon-stand-in"], clock=lambda: self.now,
                                            environ=self.env, live=lambda run: True)
        with patch.object(bench_gates.rcf, "execute", side_effect=execute), \
                patch.object(bench_gates.rcf, "archon_supported", return_value=True):
            self.dispatched()
            self.vm_agent_done()
            self.gates.bench_vm_check({})
            self.gates.bench_collect({})
        texts = [a[a.index("notice") + 1] for a in sent]
        self.assertEqual(texts, ["Bench batch planned: 3 steps; the owner's approval is next",
                                 "Bench batch dispatched: 1 bench commands ran, 1 VM steps",
                                 "Bench VM job done after 1 checks", "Bench batch collected: DONE, 1 outputs"])
        self.assertNotIn(SECRET, json.dumps(sent))


TASK_OK = {"State": "Ready", "RunLevel": "Highest", "LogonType": "Interactive", "Admin": True}
APPROVE = {"decision": "approve", "text": ""}


class VmCase(BenchCase):
    """A bench policy with a VM and the VM agent's task, a fake virsh with a scenario, a clock that tests advance
    (the gate's pause never sleeps)."""
    def setUp(self):
        super().setUp()
        self.write_policy(bench_policy(vm_env="FACTORY_BENCH_VM", agents=[{"id": "cli", "task": "Bench Agent"}], agent_start_seconds=60))
        self.env["FACTORY_BENCH_VM"] = "bench-vm"
        tools = self.root / "tools"
        tools.mkdir()
        virsh = tools / "virsh"
        virsh.write_text(FAKE_VIRSH.format(python=sys.executable), encoding="utf-8")
        virsh.chmod(0o755)
        self.scenario_file = self.root / "scenario.json"
        patcher = patch.dict(os.environ, {"PATH": str(tools) + os.pathsep + os.environ["PATH"],
                                          "VIRSH_SCENARIO": str(self.scenario_file)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.scenario(domain="shut off", task=dict(TASK_OK), starts_task=True)
        self.pauses = []
        self.gates.pause = self.pause

    def pause(self, seconds):
        self.pauses.append(seconds)
        self.now += timedelta(seconds=seconds)

    def scenario(self, **values):
        base = {"domain": "running", "task": dict(TASK_OK), "starts_task": True}
        if self.scenario_file.exists():
            base = json.loads(self.scenario_file.read_text(encoding="utf-8"))
        base.update(values)
        self.scenario_file.write_text(json.dumps(base), encoding="utf-8")

    def now_scenario(self):
        return json.loads(self.scenario_file.read_text(encoding="utf-8"))

    def virsh_calls(self):
        log = Path(str(self.scenario_file) + ".log")
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    def clear_log(self):
        log = Path(str(self.scenario_file) + ".log")
        if log.exists():
            log.unlink()

    def kinds(self):
        """The calls as short words: domstate, start, ping, read, start-task, status."""
        scenario, words, kinds = self.now_scenario(), [], {}
        for call in self.virsh_calls():
            args = call["args"]
            if args[0] != "qemu-agent-command":
                words.append(args[0])
                continue
            command = json.loads(args[2])
            if command["execute"] == "guest-exec":
                script = command["arguments"]["arg"][-1]
                words.append("start-task" if "Start-ScheduledTask" in script else "tools" if "Test-Path" in script else "read")
            else:
                words.append({"guest-ping": "ping", "guest-exec-status": "status"}[command["execute"]])
        return words

    def started(self, plan=None):
        self.planned(plan)
        self.clear_log()
        with patch.object(self.gates, "run_record", return_value=record()):
            return self.gates.bench_vm_start({"decision": dict(APPROVE)})

    def refused(self, *parts, plan=None):
        with self.assertRaises(ValueError) as caught:
            self.started(plan)
        for part in parts:
            self.assertIn(part, str(caught.exception))
        self.assertNotIn("agent_start", self.state.value)
        self.assertFalse((self.root / "artifacts" / "vm-start.json").exists())
        return str(caught.exception)


class AgentSettingTests(unittest.TestCase):
    def check(self, **overrides):
        bench_gates.bench.validate_bench(bench_policy(vm_env="FACTORY_BENCH_VM", **overrides))

    def test_good_settings(self):
        for name in ("Bench Agent", "a", "x" * 100, "Agent_1.2-b", "A b"):
            with self.subTest(name):
                self.check(agents=[{"id": "cli", "task": name}])
        for seconds in (60, 600, 3600):
            with self.subTest(seconds):
                self.check(agents=[{"id": "cli", "task": "t"}], agent_start_seconds=seconds)
        self.assertEqual(bench_gates.bench.setting(bench_policy(), "agent_start_seconds"), 600)

    def test_bad_task_names(self):
        for name in ("", " a", "a ", "x" * 101, "it's", 'a"b', "a\\b", "a\nb", "a/b", "a;b", "a*", "ä", None, 3, ["a"]):
            with self.subTest(name), self.assertRaises(ValueError) as caught:
                self.check(agents=[{"id": "cli", "task": name}])
            self.assertIn("Bench agent cli task", str(caught.exception))

    def test_a_task_needs_the_vm(self):
        with self.assertRaises(ValueError) as caught:
            bench_gates.bench.validate_bench(bench_policy(agents=[{"id": "cli", "task": "Bench Agent"}]))
        self.assertIn("agents needs vm_env", str(caught.exception))

    def test_bad_start_seconds(self):
        for seconds in (59, 3601, 0, -1, "60", 60.0, True, None):
            with self.subTest(seconds), self.assertRaises(ValueError) as caught:
                self.check(agents=[{"id": "cli", "task": "t"}], agent_start_seconds=seconds)
            self.assertIn("agent_start_seconds", str(caught.exception))

    def test_the_script_never_holds_a_quote_from_the_name(self):
        for name in ("it's", 'a"b', "a'; Remove-Item x; '", ""):
            with self.subTest(name), self.assertRaises(ValueError):
                bench_gates.task_script(name)
        script = bench_gates.task_script("Bench Agent")
        self.assertIn("'Bench Agent'", script)
        self.assertNotIn('"', script)
        self.assertIn("Start-ScheduledTask -TaskName 'Bench Agent'", bench_gates.task_script("Bench Agent", start=True))


class VmPreflightTests(VmCase):
    def test_a_shut_off_vm_passes_with_a_task(self):
        self.assertTrue(self.gates.bench_preflight({})["ready"])
        self.assertEqual(self.kinds(), ["domstate"])

    def test_a_running_vm_passes(self):
        self.scenario(domain="running")
        self.assertTrue(self.gates.bench_preflight({})["ready"])

    def test_other_states_and_a_missing_domain_are_refused(self):
        for domain in ("paused", "crashed", "in shutdown", None):
            with self.subTest(domain):
                self.scenario(domain=domain)
                with self.assertRaises(ValueError) as caught:
                    self.gates.bench_preflight({})
                self.assertIn("neither running nor shut off", str(caught.exception))
                self.assertIn("FACTORY_BENCH_VM", str(caught.exception))
                self.assertNotIn("bench-vm", str(caught.exception))

    def test_without_a_task_a_shut_off_vm_is_still_refused(self):
        self.write_policy(bench_policy(vm_env="FACTORY_BENCH_VM"))
        with self.assertRaises(ValueError) as caught:
            self.gates.bench_preflight({})
        self.assertIn("is not running", str(caught.exception))


class VmStartTests(VmCase):
    def test_from_shut_off_the_vm_and_the_task_are_started(self):
        self.scenario(ping_failures=2)
        result = self.started()
        self.assertEqual(result, {"agent": "cli", "vm_started": True, "agent_started": True, "run_level": "Highest",
                                  "logon_type": "Interactive", "seconds": 15})  # two pings failed, then one pause for the task
        self.assertEqual(self.kinds()[:4], ["domstate", "start", "ping", "ping"])
        self.assertEqual(self.kinds().count("start-task"), 1)
        self.assertEqual(self.pauses, [5, 5, 5])
        self.assertEqual(json.loads(self.artifact("vm-start.json")), result)
        self.assertEqual(self.state.value["agent_start"], result)
        self.assertEqual(self.notices[-1], "Bench VM agent running: VM started, agent started, " + str(result["seconds"]) + " seconds")
        self.assertNotIn("Bench Agent", self.artifact("vm-start.json"))

    def test_a_running_vm_and_a_running_task_start_nothing(self):
        self.scenario(domain="running", task={**TASK_OK, "State": "Running"})
        result = self.started()
        self.assertEqual((result["vm_started"], result["agent_started"]), (False, False))
        self.assertEqual(self.kinds(), ["domstate", "ping", "read", "status"])
        self.assertEqual(self.pauses, [])

    def test_a_running_vm_with_a_ready_task_starts_only_the_task(self):
        self.scenario(domain="running")
        result = self.started()
        self.assertEqual((result["vm_started"], result["agent_started"]), (False, True))
        self.assertNotIn("start", self.kinds())

    def test_the_calls_are_argv_arrays_and_the_guest_commands_are_json(self):
        self.started()
        calls = self.virsh_calls()
        self.assertTrue(all(c["uri"] is None for c in calls))
        reads = [json.loads(c["args"][2]) for c in calls if c["args"][0] == "qemu-agent-command"
                 and json.loads(c["args"][2])["execute"] == "guest-exec"]
        self.assertEqual(reads[0]["arguments"]["path"], bench_gates.POWERSHELL)
        self.assertEqual(reads[0]["arguments"]["arg"][:3], ["-NoProfile", "-NonInteractive", "-Command"])
        self.assertIs(reads[0]["arguments"]["capture-output"], True)
        self.assertIn("'Bench Agent'", reads[0]["arguments"]["arg"][3])
        self.assertIn("Start-ScheduledTask -TaskName 'Bench Agent'", reads[1]["arguments"]["arg"][3])
        for call in calls:
            self.assertIn(call["args"][1], ("bench-vm",))

    def test_the_libvirt_uri_is_passed_to_every_call(self):
        self.write_policy(bench_policy(vm_env="FACTORY_BENCH_VM", libvirt_uri_env="FACTORY_BENCH_LIBVIRT_URI",
                                       agents=[{"id": "cli", "task": "Bench Agent"}], agent_start_seconds=60))
        self.env["FACTORY_BENCH_LIBVIRT_URI"] = "qemu:///system"
        self.started()
        self.assertTrue(self.virsh_calls())
        self.assertTrue(all(c["uri"] == "qemu:///system" for c in self.virsh_calls()))

    def test_a_resume_returns_the_record_and_calls_nothing(self):
        result = self.started()
        calls = len(self.virsh_calls())
        self.assertEqual(self.gates.bench_vm_start({"decision": dict(APPROVE)}), result)
        self.assertEqual(len(self.virsh_calls()), calls)

    def test_a_failed_start_while_the_run_holds_the_bench_lock_releases_it_in_finish(self):
        self.scenario(task={**TASK_OK, "RunLevel": "Limited"})
        self.planned()
        with patch.object(self.gates, "run_record", return_value=record()):
            self.assertEqual(self.gates.bench_queue_check({"decision": dict(APPROVE)})["state"], "ready")
        self.assertEqual(json.loads((self.jobs / ".lock" / "owner.json").read_text(encoding="utf-8"))["run_id"], RUN_ID)
        with patch.object(self.gates, "run_record", return_value=record()):
            with self.assertRaises(ValueError) as caught:
                self.gates.bench_vm_start({"decision": dict(APPROVE)})
        self.assertIn("highest privileges", str(caught.exception))
        self.assertTrue((self.jobs / ".lock").exists())  # held until finish
        result = self.gates.bench_finish({})
        self.assertEqual(result["errors"], [])
        self.assertIn("lock", result["done"])
        self.assertFalse((self.jobs / ".lock").exists())
        self.assertFalse((self.jobs / ".queue").exists() and any((self.jobs / ".queue").iterdir()))

    def test_a_task_with_limited_rights_is_refused(self):
        self.scenario(task={**TASK_OK, "RunLevel": "Limited"})
        message = self.refused("(agents) must run with highest privileges", "administrator rights")
        self.assertNotIn("start-task", self.kinds())
        self.assertNotIn("Bench Agent", message)

    def test_a_task_whose_user_is_no_administrator_is_refused(self):
        self.scenario(task={**TASK_OK, "Admin": False})
        self.refused("must run as a member of the local Administrators group", "administrator rights")
        self.assertNotIn("start-task", self.kinds())

    def test_a_task_with_a_stored_password_is_refused(self):
        self.scenario(task={**TASK_OK, "LogonType": "Password"})
        self.refused("(agents) must run only when the user is logged on")
        self.assertNotIn("start-task", self.kinds())

    def test_a_missing_task_is_refused(self):
        self.scenario(task=None)
        self.refused("(agents) does not exist in the VM")

    def test_a_disabled_task_is_refused(self):
        self.scenario(task={**TASK_OK, "State": "Disabled"})
        self.refused("is disabled")
        self.assertNotIn("start-task", self.kinds())

    def test_a_guest_agent_that_never_answers_fails_at_the_deadline(self):
        self.scenario(ping_failures=10 ** 6)
        message = self.refused("did not answer within agent_start_seconds (60)", "QEMU guest agent")
        self.assertEqual(self.now, NOW + timedelta(seconds=60))
        self.assertEqual(self.kinds().count("ping"), 13)  # at 0, 5, ... 60 seconds
        self.assertNotIn("read", self.kinds())
        self.assertNotIn("bench-vm", message)

    def test_a_task_that_never_runs_fails_with_the_autologon_hint(self):
        self.scenario(starts_task=False)
        self.refused("did not reach the state Running within agent_start_seconds (60)", "autologon")
        self.assertGreaterEqual(self.now, NOW + timedelta(seconds=60))
        self.assertEqual(self.kinds().count("start-task"), 1)

    def test_a_failing_start_of_the_task_is_refused(self):
        self.scenario(start_exit=1)
        self.refused("Starting the VM agent task of cli (agents) failed")

    def test_malformed_guest_output_fails_closed(self):
        for raw in ("not json", "[]", "{}", '{"found": "yes"}', json.dumps({"found": True, "State": "Ready"}),
                    json.dumps({"found": True, "State": "Ready", "RunLevel": 1, "LogonType": "Interactive"}),
                    json.dumps({"found": True, "State": "Ready", "RunLevel": "Highest; x", "LogonType": "Interactive"}),
                    json.dumps({"found": True, "State": "Ready", "RunLevel": "Highest", "LogonType": "Interactive"}),
                    json.dumps({"found": True, "State": "Ready", "RunLevel": "Highest", "LogonType": "Interactive",
                                "Admin": "true"}),
                    "\xff\xfe"):
            with self.subTest(raw):
                self.setUp_again()
                self.scenario(domain="running", raw_out=raw)
                self.refused("Reading the VM agent task of cli (agents) failed")

    def setUp_again(self):
        """A fresh run state for the next case of a subtest loop."""
        self.state.revision, self.state.value = 0, {}
        shutil.rmtree(self.root / "artifacts", ignore_errors=True)

    def test_a_guest_answer_that_is_not_json_or_not_an_object_fails_closed(self):
        self.scenario(domain="running", raw_answer="garbage " + SECRET)
        message = self.refused("The guest agent")
        self.assertNotIn(SECRET, message)
        self.assertNotIn("read", self.kinds())

    def test_a_guest_answer_without_a_return_fails_closed(self):
        self.scenario(domain="running", raw_answer=json.dumps({"error": {"desc": SECRET}}))
        self.assertNotIn(SECRET, self.refused("The guest agent"))

    def test_the_task_read_retries_only_after_this_run_started_the_vm(self):
        self.scenario(read_failures=2)
        self.assertEqual(self.started()["vm_started"], True)
        self.assertEqual(self.kinds().count("read"), 3 + 1)  # three reads, then one to see Running
        self.setUp_again()
        self.scenario(domain="running", read_failures=2, task=dict(TASK_OK))
        self.refused("Reading the VM agent task of cli (agents) failed")

    def test_a_task_read_that_keeps_failing_stops_at_the_deadline(self):
        self.scenario(read_failures=10 ** 6)
        self.refused("Reading the VM agent task of cli (agents) failed")
        self.assertGreaterEqual(self.now, NOW + timedelta(seconds=60))

    def test_a_command_that_never_exits_stops_at_the_deadline(self):
        self.scenario(domain="running", slow_status=10 ** 6)
        self.refused("did not end in time")
        self.assertGreaterEqual(self.now, NOW + timedelta(seconds=60))

    def test_a_failed_start_is_forgiven_when_the_vm_runs_after_all(self):
        self.scenario(domain="running", start_fails=True)
        with patch.object(self.gates, "domstate", side_effect=["shut off", "running"]):
            result = self.started()
        self.assertEqual(result["vm_started"], False)

    def test_a_failed_start_of_a_vm_that_stays_off_is_refused(self):
        self.scenario(start_fails=True)
        self.refused("Starting the VM (FACTORY_BENCH_VM) failed")

    def test_other_states_are_refused(self):
        for domain in ("paused", "crashed", None):
            with self.subTest(domain):
                self.setUp_again()
                self.scenario(domain=domain)
                self.refused("neither running nor shut off")
                self.assertNotIn("start", self.kinds())

    def test_the_owners_approval_is_checked_against_archons_record(self):
        self.planned()
        self.clear_log()
        calls = 0
        for answer, found in (({"decision": "approve", "text": ""}, record("reject")),
                              ({"decision": "reject", "text": ""}, record("reject")),
                              ({"decision": "approve", "text": ""}, {"events": []}),
                              ({"text": ""}, record())):
            with self.subTest(found=found), patch.object(self.gates, "run_record", return_value=found):
                with self.assertRaises(ValueError):
                    self.gates.bench_vm_start({"decision": answer})
        self.assertEqual(len(self.virsh_calls()), calls)

    def test_a_batch_without_a_vm_step_or_a_task_starts_nothing(self):
        self.planned({"steps": [{"kind": "command", "id": "mark", "params": {"name": "x"}, "phase": "before"}]})
        self.clear_log()
        with patch.object(self.gates, "run_record", return_value=record()):
            with self.assertRaises(ValueError) as caught:
                self.gates.bench_vm_start({"decision": dict(APPROVE)})
        self.assertIn("nothing to start", str(caught.exception))
        self.assertNotIn("start", self.kinds())

    def test_the_route_of_vm_start_comes_from_the_plan_and_the_policy(self):
        self.assertIs(self.planned()["vm_start"], True)
        self.setUp_again()
        self.assertIs(self.planned({"steps": [{"kind": "command", "id": "mark", "params": {"name": "x"},
                                               "phase": "before"}]})["vm_start"], False)
        self.setUp_again()
        self.write_policy(bench_policy(vm_env="FACTORY_BENCH_VM"))
        self.scenario(domain="running")
        self.assertIs(self.planned()["vm_start"], False)

    def test_the_node_timeout_covers_the_longest_start(self):
        longest = bench_gates.bench.LIMITS["agent_start_seconds"][2]
        self.assertGreaterEqual(bench_gates.NODE_TIMEOUT_SECONDS["vm-start"],
                                longest + bench_gates.rcf.GATE_MARGIN_SECONDS)

    def test_a_started_batch_dispatches_as_before(self):
        self.started()
        with patch.object(self.gates, "run_record", return_value=record()):
            result = self.gates.bench_dispatch({"decision": dict(APPROVE)})
        self.assertTrue(result["vm"])
        self.assertTrue((self.job_dir() / "JOB.json").is_file())


def agent_plan(agent=None, **overrides):
    step = {"kind": "vm", "program": "none", "text": "Read the radio and save the image.", "outputs": ["read-1.img"]}
    if agent is not None:
        step["agent"] = agent
    return vm_plan(steps=[step], **overrides)


class VmToolsTests(VmCase):
    TOOLS = "tools/vm.winget.yaml"
    DIR = "C:\\BenchTools\\applied"

    def setUp(self):
        super().setUp()
        (self.repo / "tools").mkdir()
        self.tools_file = self.repo / self.TOOLS
        self.tools_file.write_text("properties:\n  resources: []\n", encoding="utf-8")
        self.sha = hashlib.sha256(self.tools_file.read_bytes()).hexdigest()
        self.write_policy(bench_policy(vm_env="FACTORY_BENCH_VM", agents=[{"id": "cli", "task": "Bench Agent"}], agent_start_seconds=60,
                                       vm_tools=self.TOOLS))
        self.env["FACTORY_BENCH_VM_TOOLS_DIR"] = self.DIR
        self.scenario(domain="running", fingerprint="present")

    def checks(self):
        """The fingerprint scripts the gate sent."""
        found = []
        for call in self.virsh_calls():
            if call["args"][0] == "qemu-agent-command":
                command = json.loads(call["args"][2])
                if command["execute"] == "guest-exec" and "Test-Path" in command["arguments"]["arg"][-1]:
                    found.append(command["arguments"]["arg"][-1])
        return found

    def test_a_recorded_fingerprint_passes_and_the_check_is_one_read_only_call(self):
        result = self.started()
        self.assertEqual(result["agent"], "cli")
        self.assertEqual(self.checks(), ["$ErrorActionPreference = 'Stop'; if (Test-Path -LiteralPath '" + self.DIR + "\\"
                                         + self.sha + ".applied' -PathType Leaf) { 'present' } else { 'absent' }"])
        self.assertEqual(self.kinds(), ["domstate", "ping", "tools", "status", "read", "status", "start-task", "status", "read", "status"])
        self.assertNotIn('"', self.checks()[0])

    def test_a_missing_fingerprint_stops_the_batch_and_names_the_step(self):
        self.scenario(fingerprint="absent")
        message = self.refused("The VM tools are not applied", self.sha + ".applied", "tools/bench_vm_tools.py", self.TOOLS)
        self.assertNotIn("start-task", self.kinds())
        self.assertNotIn("read", self.kinds())  # the agent task is not touched

    def test_a_changed_file_has_another_fingerprint(self):
        self.tools_file.write_text("properties:\n  resources: [x]\n", encoding="utf-8")
        self.scenario(fingerprint="absent")
        self.refused(hashlib.sha256(self.tools_file.read_bytes()).hexdigest() + ".applied")
        self.assertIn(hashlib.sha256(self.tools_file.read_bytes()).hexdigest(), self.checks()[0])

    def test_a_missing_file_in_the_checkout_fails_before_the_vm_is_used(self):
        self.tools_file.unlink()
        self.refused("is not a regular file in the checkout")
        self.assertEqual(self.kinds(), [])

    def test_a_link_as_the_file_is_refused(self):
        self.tools_file.unlink()
        outside = self.root / "outside.yaml"
        outside.write_text("x", encoding="utf-8")
        self.tools_file.symlink_to(outside)
        self.refused("is not a regular file in the checkout")

    def test_a_missing_machine_setting_fails_closed_before_the_vm_is_used(self):
        del self.env["FACTORY_BENCH_VM_TOOLS_DIR"]
        self.refused("FACTORY_BENCH_VM_TOOLS_DIR", "is not set", "archon serve")
        self.assertEqual(self.kinds(), [])

    def test_a_setting_that_is_no_plain_windows_folder_is_refused(self):
        for bad in ("applied", "C:\\a b", "C:\\a'b", "C:\\..\\x", "C:\\"):
            self.env["FACTORY_BENCH_VM_TOOLS_DIR"] = bad
            self.refused("must be a Windows folder")

    def test_a_guest_error_fails_closed(self):
        self.scenario(tools_failures=1)
        self.refused("Checking the VM tools failed")
        self.assertNotIn("start-task", self.kinds())

    def test_an_answer_that_is_neither_present_nor_absent_fails_closed(self):
        self.scenario(fingerprint="True")
        self.refused("Checking the VM tools failed", "unknown form")

    def test_a_vm_this_run_started_gets_another_try_for_the_check(self):
        self.scenario(domain="shut off", tools_failures=1)
        result = self.started()
        self.assertTrue(result["vm_started"])
        self.assertEqual(self.kinds().count("tools"), 2)

    def test_without_vm_tools_nothing_is_checked(self):
        self.write_policy(bench_policy(vm_env="FACTORY_BENCH_VM", agents=[{"id": "cli", "task": "Bench Agent"}], agent_start_seconds=60))
        del self.env["FACTORY_BENCH_VM_TOOLS_DIR"]
        self.scenario(fingerprint="absent")
        self.started()
        self.assertEqual(self.checks(), [])
        self.assertNotIn("tools", self.kinds())

    def test_the_resume_of_a_started_agent_checks_nothing_again(self):
        self.started()
        self.scenario(fingerprint="absent")
        self.clear_log()
        self.gates.bench_vm_start({"decision": dict(APPROVE)})
        self.assertEqual(self.virsh_calls(), [])


class TwoAgentsTests(VmCase):
    """A policy with a command agent and a GUI agent: the job names one, vm-start starts that one's task only."""
    def setUp(self):
        super().setUp()
        self.write_policy(bench_policy(vm_env="FACTORY_BENCH_VM", agent_start_seconds=60,
                                       agents=[{"id": "cli", "task": "Task CLI"}, {"id": "gui", "task": "Task GUI"}]))

    def setUp_again(self):
        self.state.revision, self.state.value = 0, {}
        shutil.rmtree(self.root / "artifacts", ignore_errors=True)

    def task_names(self):
        """The task names in the guest commands of the calls, in order."""
        names = []
        for call in self.virsh_calls():
            if call["args"][0] != "qemu-agent-command":
                continue
            command = json.loads(call["args"][2])
            if command["execute"] == "guest-exec":
                script = command["arguments"]["arg"][-1]
                names += [n for n in ("Task CLI", "Task GUI") if "'" + n + "'" in script]
        return names

    def test_vm_start_starts_the_task_of_the_agent_the_plan_names(self):
        result = self.started(agent_plan("gui"))
        self.assertEqual(result["agent"], "gui")
        self.assertEqual(json.loads(self.artifact("vm-start.json"))["agent"], "gui")
        self.assertEqual(self.state.value["agent_start"], result)
        self.assertEqual(set(self.task_names()), {"Task GUI"})
        self.assertEqual(self.task_names().count("Task GUI"), 3)  # read, start, read again
        self.assertNotIn("Task GUI", self.artifact("vm-start.json"))

    def test_the_other_agent_gets_its_own_task(self):
        self.assertEqual(self.started(agent_plan("cli"))["agent"], "cli")
        self.assertEqual(set(self.task_names()), {"Task CLI"})

    def test_the_checks_hold_for_the_task_of_that_agent(self):
        self.scenario(task={**TASK_OK, "RunLevel": "Limited"})
        message = self.refused("The VM agent task of gui (agents) must run with highest privileges", plan=agent_plan("gui"))
        self.assertNotIn("Task GUI", message)
        self.assertEqual(set(self.task_names()), {"Task GUI"})

    def test_a_missing_task_names_the_agent(self):
        self.scenario(task=None)
        self.refused("The VM agent task of cli (agents) does not exist in the VM", plan=agent_plan("cli"))

    def test_the_plan_gate_refuses_a_plan_without_an_agent_or_with_two(self):
        self.gates.bench_preflight({})
        self.gates.bench_plan_start({})
        result = self.gates.bench_plan_check({"report": agent_plan()})
        self.assertEqual(result["status"], "REWORK")
        self.assertIn("the policy has several agents", result["problems"][0])
        steps = agent_plan("cli")["steps"] + [{"kind": "vm", "program": "none", "text": "More.", "outputs": [], "agent": "gui"}]
        self.gates.bench_plan_start({})
        result = self.gates.bench_plan_check({"report": vm_plan(steps=steps)})
        self.assertEqual(result["status"], "REWORK")
        self.assertIn("one batch is one job for one agent", result["problems"][0])

    def test_vm_start_is_for_a_batch_with_a_vm_step_and_a_policy_with_agents(self):
        self.assertIs(self.planned(agent_plan("gui"))["vm_start"], True)
        self.setUp_again()
        self.write_policy(bench_policy(vm_env="FACTORY_BENCH_VM",
                                       agents=[{"id": "cli", "task": "Task CLI"}, {"id": "gui", "task": "Task GUI"}]))
        plan = {"steps": [{"kind": "command", "id": "mark", "params": {"name": "x"}, "phase": "before"}]}
        self.assertIs(self.planned(plan)["vm_start"], False)

    def test_the_owner_reads_the_agent_in_the_batch_text_and_the_ask(self):
        owner = self.planned(agent_plan("gui"))["ask"]
        batch = (self.gates.artifacts / "batch.txt").read_text(encoding="utf-8")
        self.assertIn("1. VM agent gui: Read the radio and save the image.", batch)
        self.assertIn("Step 1, VM agent gui: Read the radio and save the image.", owner)

    def test_the_job_and_the_sheet_name_the_agent(self):
        self.started(agent_plan("gui"))
        with patch.object(self.gates, "run_record", return_value=record()):
            self.gates.bench_dispatch({"decision": dict(APPROVE)})
        job = json.loads((self.job_dir() / "JOB.json").read_text(encoding="utf-8"))
        self.assertEqual(job["agent"], "gui")
        sheet = (self.job_dir() / "SHEET.md").read_text(encoding="utf-8")
        self.assertIn("This job is for the agent gui.", sheet)


class SingleAgentJobTests(VmCase):
    def test_a_single_agent_is_the_agent_of_the_job_and_the_job_names_it(self):
        self.started()
        with patch.object(self.gates, "run_record", return_value=record()):
            self.gates.bench_dispatch({"decision": dict(APPROVE)})
        job = json.loads((self.job_dir() / "JOB.json").read_text(encoding="utf-8"))
        self.assertEqual(job["agent"], "cli")
        self.assertEqual(json.loads(self.artifact("vm-start.json"))["agent"], "cli")

    def test_a_policy_without_agents_writes_a_job_without_agent(self):
        self.write_policy(bench_policy(vm_env="FACTORY_BENCH_VM"))
        self.scenario(domain="running")
        self.dispatched()
        job = json.loads((self.job_dir() / "JOB.json").read_text(encoding="utf-8"))
        self.assertNotIn("agent", job)
        self.assertNotIn("for the agent", (self.job_dir() / "SHEET.md").read_text(encoding="utf-8"))


class MainTests(unittest.TestCase):
    def test_main_hands_bench_actions_to_the_bench_gates(self):
        with patch.object(sys, "argv", ["rcf.py", "bench_nothing"]), patch.dict(os.environ, {"INPUTS_DATA": "{}"}):
            with patch("sys.stderr") as err:
                self.assertEqual(rcf.main(), 1)
        self.assertIn("Unknown action: bench_nothing", "".join(str(c.args[0]) for c in err.write.call_args_list))
        with patch.object(sys, "argv", ["rcf.py", "bench_result"]), patch.dict(os.environ, {"INPUTS_DATA": "{}"}), \
                patch.object(bench_gates, "run_action", return_value={"ok": True}) as action, patch("sys.stdout"):
            self.assertEqual(rcf.main(), 0)
        action.assert_called_once_with("bench_result", {})


if __name__ == "__main__":
    unittest.main()
