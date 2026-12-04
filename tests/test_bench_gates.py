"""Gate actions of the rcf-bench workflow (docs/bench.md, "rcf-bench workflow"). The bench host is tests/sshstub.py:
no network, no real SSH. Names and values are invented."""
from __future__ import annotations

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
import bench_gates  # noqa: E402
import rcf  # noqa: E402

RUN_ID = "abcdef01-2345-6789-abcd-ef0123456789"
OTHER_RUN = "99999999-0000-0000-0000-000000000000"
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
TOUCH = shutil.which("touch") or "/usr/bin/touch"
FALSE = shutil.which("false") or "/usr/bin/false"
SECRET = "INVENTED-OUTPUT-CONTENT"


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
                      {"kind": "vm", "text": "Read the radio and save the image.", "outputs": ["read-1.img"]},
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
        self.env = {"FACTORY_BENCH_HOST": self.stub.alias, "FACTORY_BENCH_JOBS": str(self.jobs)}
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
        self.refused("FACTORY_BENCH_HOST")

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
        self.assertEqual(self.git("status", "--porcelain"), "")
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
        self.assertIn("argv: " + TOUCH + " before-1", result["batch"])
        self.assertIn("VM agent: Read the radio and save the image.", result["batch"])
        self.assertIn("Outputs: read-1.img", result["batch"])
        self.assertIn(result["digest"][:16], result["batch"])
        self.assertEqual(self.state.value["stage"], "APPROVAL")

    def test_the_gate_stops_after_four_plans(self):
        for number in range(1, bench_gates.PLAN_ROUNDS + 1):
            self.assertEqual(self.gates.bench_plan_start({})["round"], number)
            checked = self.gates.bench_plan_check({"report": {"steps": []}})
            self.assertEqual(checked["done"], number == bench_gates.PLAN_ROUNDS)
        self.assertEqual(checked["status"], "STOPPED")
        result = self.gates.bench_plan_result({})
        self.assertEqual((result["status"], result["batch"]), ("STOPPED", ""))
        self.assertIn("after 4 plans", result["reason"])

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
        self.assertEqual(self.gates.bench_result({})["status"], "REJECTED")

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
        # JOB.json is written last: the VM agent picks a job by it.
        writes = [c["command"] for c in self.stub.calls() if c["ok"] and "partial" in c["command"]]
        self.assertTrue(writes[-1].rstrip("'").endswith("/JOB.json"), writes[-1])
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

    def test_a_failed_before_step_fails_dispatch_and_finish_cleans_up(self):
        plan = vm_plan(steps=[{"kind": "command", "id": "fail", "params": {}, "phase": "before"},
                              {"kind": "vm", "text": "Read.", "outputs": []},
                              {"kind": "command", "id": "mark", "params": {"name": "after-1"}, "phase": "after"}])
        with self.assertRaises(ValueError) as caught:
            self.dispatched(plan)
        self.assertIn("Step 1 (fail) exited with 1", str(caught.exception))
        self.assertFalse(self.job_dir().exists())
        self.assertTrue((self.jobs / ".lock").exists())
        self.gates.bench_finish({})
        self.assertTrue(Path(self.stub.path("after-1")).exists())  # the after step cleans up what a before step began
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

    def test_liveness_fails_closed(self):
        with patch.object(bench_gates.rcf, "run_is_live", create=True, side_effect=RuntimeError("unknown")):
            self.assertTrue(bench_gates.is_live(OTHER_RUN))
        with patch.object(bench_gates.rcf, "run_is_live", create=True, return_value=False):
            self.assertFalse(bench_gates.is_live(OTHER_RUN))
        with patch.object(bench_gates, "rcf", object()):
            self.assertTrue(bench_gates.is_live(OTHER_RUN))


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
