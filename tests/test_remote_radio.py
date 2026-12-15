"""Remote radio checks in rcf-deliver (docs/bench.md, "Remote radio checks in rcf-deliver"; issue #209).

A radio with host_env is on the bench host. The radio gate takes the bench lock, brings the validated commit to the
project's clone there, runs each check under bubblewrap with only the port bound, copies the logs and outputs back and
releases the lock, also after a failure. Tests use tests/sshstub.py for SSH and a stand-in bwrap that records its
arguments; nothing leaves this machine.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_rcf as base  # the module, not its classes: discovery would run every imported test class again
from sshstub import SshStub

rcf = base.rcf
remote = rcf.remote
PY = base.PY
BENCH = {"host_env": "RCF_TEST_BENCH_HOST", "jobs_env": "RCF_TEST_BENCH_JOBS", "lock_wait_seconds": 0,
         "commands": [{"id": "noop", "argv": ["true"]}]}

CHECK_SCRIPT = (
    "import os, sys\n"
    "port, out = sys.argv[1], sys.argv[2]\n"
    "assert os.path.exists('remote_check.py'), 'not in the clone'\n"
    "assert os.path.exists(port), 'no port'\n"
    "open(os.path.join(out, 'image.bin'), 'wb').write(b'x')\n"
    "import time\n"
    "time.sleep(float(os.environ.get('RCF_FAKE_RADIO_SLEEP', '0')))\n"
    "print('read ok')\n"
    "if os.environ.get('RCF_FAKE_RADIO_DIRTY'):\n"
    "    open('left.txt', 'w').write('x')\n"
    "sys.exit(int(os.environ.get('RCF_FAKE_RADIO_EXIT', '0')))\n")

# A stand-in for bubblewrap: records its arguments, then runs what follows "--".
FAKE_BWRAP = (
    "#!{python} -I\n"
    "import json, os, sys\n"
    "args = sys.argv[1:]\n"
    "with open(os.environ['RCF_FAKE_BWRAP_LOG'], 'a', encoding='utf-8') as f:\n"
    "    f.write(json.dumps(args) + '\\n')\n"
    "if os.environ.get('RCF_FAKE_BWRAP_BROKEN'):\n"
    "    sys.exit(1)\n"
    "rest = args[args.index('--') + 1:]\n"
    "os.execvp(rest[0], rest)\n")


# A stand-in for coreutils timeout: records its arguments, runs the command, sends SIGTERM at the timeout and SIGKILL
# after the kill delay, and exits 124 (or 137) as timeout does.
FAKE_TIMEOUT = (
    "#!{python} -I\n"
    "import json, os, subprocess, sys\n"
    "args = sys.argv[1:]\n"
    "with open(os.environ['RCF_FAKE_TIMEOUT_LOG'], 'a', encoding='utf-8') as f:\n"
    "    f.write(json.dumps(args) + '\\n')\n"
    "kill_after, seconds, command = float(args[0].split('=', 1)[1]), float(args[1]), args[2:]\n"
    "child = subprocess.Popen(command)\n"
    "try:\n"
    "    sys.exit(child.wait(timeout=seconds))\n"
    "except subprocess.TimeoutExpired:\n"
    "    child.terminate()\n"
    "    try:\n"
    "        child.wait(timeout=kill_after)\n"
    "    except subprocess.TimeoutExpired:\n"
    "        child.kill()\n"
    "        child.wait()\n"
    "        sys.exit(137)\n"
    "    sys.exit(124)\n")


def own_tests_only(cls):
    """A subclass inherits the tests of its base. Keep only the ones the subclass defines."""
    for name in dir(cls):
        if name.startswith("test") and name not in cls.__dict__:
            setattr(cls, name, None)
    return cls


def fake_bwrap(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in (("bwrap", FAKE_BWRAP), ("timeout", FAKE_TIMEOUT)):
        path = folder / name
        path.write_text(text.format(python=sys.executable), encoding="utf-8")
        path.chmod(0o755)


@own_tests_only
class RemoteRadioTests(base.RadioTests):
    def radio_policy(self, **overrides):
        radio = super().radio_policy(host_env="RCF_TEST_BENCH_HOST", checkouts_env="RCF_TEST_BENCH_CHECKOUTS",
                                     checks=[{"id": "radio-read", "argv": [PY, "remote_check.py", "{port}", "{out}"],
                                              "timeout_seconds": 60},
                                             {"id": "radio-write", "argv": [PY, "remote_check.py", "{port}", "{out}"],
                                              "writes": True}])
        radio.update(overrides)
        return radio

    def start(self, **overrides):
        overrides.setdefault("bench", BENCH)
        return super().start(**overrides)

    def setUp(self):
        super().setUp()
        self.write("remote_check.py", CHECK_SCRIPT)
        self.git("add", "-A")
        self.git("commit", "-qm", "remote check")
        self.stub = SshStub()
        self.stub.__enter__()
        self.addCleanup(self.stub.__exit__, None, None, None)
        self.jobs = Path(self.stub.path("jobs"))
        self.jobs.mkdir()
        self.checkouts = Path(self.stub.path("checkouts"))
        self.bwrap_log = self.root / "bwrap.jsonl"
        tools = self.root / "bench-tools"
        fake_bwrap(tools)
        env = patch.dict(os.environ, {"RCF_TEST_BENCH_HOST": self.stub.alias, "RCF_TEST_BENCH_JOBS": str(self.jobs),
                                      "RCF_TEST_BENCH_CHECKOUTS": str(self.checkouts),
                                      "RCF_FAKE_BWRAP_LOG": str(self.bwrap_log),
                                      "RCF_FAKE_TIMEOUT_LOG": str(self.root / "timeout.jsonl"),
                                      "PATH": str(tools) + os.pathsep + os.environ["PATH"]})
        env.start()
        self.addCleanup(env.stop)

    def ready(self, check="radio-read"):
        self.approve_radio(check)
        verdict = self.validated_round()
        self.assertTrue(verdict["ready"], verdict)
        return verdict

    def saved(self):
        return json.loads((self.gates.artifacts / "rounds/1/radio.json").read_text(encoding="utf-8"))

    def clone(self):
        found = [p for p in self.checkouts.iterdir() if not p.name.startswith(".")]
        self.assertEqual(len(found), 1, found)
        return found[0]

    def bwrap_calls(self):
        if not self.bwrap_log.exists():
            return []
        return [json.loads(line) for line in self.bwrap_log.read_text(encoding="utf-8").splitlines()]

    def lock(self):
        return self.jobs / remote.LOCK_DIR

    def hold_lock(self, run_id):
        self.lock().mkdir()
        (self.lock() / remote.LOCK_OWNER).write_text(json.dumps({"run_id": run_id}) + "\n", encoding="utf-8")

    def test_the_check_runs_on_the_bench_host_at_the_validated_commit(self):
        self.ready()
        plan, radio, result = self.session()
        self.assertIn("on the bench host", (self.gates.artifacts / base.rcf.RADIO_SESSION).read_text(encoding="utf-8"))
        self.assertEqual(radio["status"], "PASS", radio)
        self.assertTrue(result["ready"], result)
        commit = self.gates.state.value["verdict"]["commit"]
        clone = self.clone()
        self.assertEqual(subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"], capture_output=True,
                                        text=True).stdout.strip(), commit)
        saved = self.saved()
        self.assertTrue(saved["host"])
        self.assertEqual([(c["id"], c["host"], c["exit_code"]) for c in saved["checks"]], [("radio-read", True, 0)])
        out = self.gates.artifacts / "rounds/1/radio/radio-read"
        self.assertEqual((out / "image.bin").read_bytes(), b"x")  # the check's {out}, copied back
        self.assertIn("read ok", (out / "log.txt").read_text(encoding="utf-8"))
        # Under bubblewrap: an empty /dev with only the port bound, then the check's argv with {port} filled in.
        run = [c for c in self.bwrap_calls() if PY in c]
        self.assertEqual(len(run), 1, self.bwrap_calls())
        port = os.path.realpath(base.RADIO_PORT)
        self.assertEqual(run[0][:7], ["--die-with-parent", "--bind", "/", "/", "--dev", "/dev", "--dev-bind"])
        self.assertIn(port, run[0][:run[0].index("--")])
        self.assertEqual(run[0][run[0].index("--") + 1:][:3], [PY, "remote_check.py", base.RADIO_PORT])
        # The run leaves only the clone: no lock, no bundle, no output folder.
        self.assertFalse(self.lock().exists())
        self.assertEqual(sorted(p.name for p in self.checkouts.iterdir()), [clone.name])
        self.assertTrue(all(c["ok"] for c in self.stub.calls()))

    def test_the_bench_host_ends_a_check_at_its_own_timeout(self):
        """A check orphaned by a killed gate still ends: coreutils timeout runs bwrap on the bench host."""
        self.approve_radio()
        self.validated_round()
        self.ready_policy_check_timeout(1)
        with patch.dict(os.environ, {"RCF_FAKE_RADIO_SLEEP": "20"}):
            _, radio, _ = self.session()
        self.assertEqual(radio["status"], "FAIL")
        check = self.saved()["checks"][0]
        self.assertEqual((check["exit_code"], check["timed_out"]), (124, True))
        runs = [json.loads(line) for line in (self.root / "timeout.jsonl").read_text(encoding="utf-8").splitlines()]
        run = [r for r in runs if "bwrap" in r]
        self.assertEqual(len(run), 1, runs)
        self.assertEqual(run[0][:4], ["--kill-after=30", "1", "bwrap", "--die-with-parent"])
        self.assertFalse(self.lock().exists())

    def ready_policy_check_timeout(self, seconds):
        """Set the frozen policy's first remote check to a short timeout (the run uses the policy of its start)."""
        frozen = self.gates.policy()
        frozen["radio"]["checks"][0]["timeout_seconds"] = seconds
        self.gates.policy = lambda: frozen

    @unittest.skipIf(shutil.which("timeout"), "this machine has timeout")
    def test_a_bench_host_without_timeout_fails_closed(self):
        self.ready()
        (self.root / "bench-tools" / "timeout").unlink()
        _, radio, _ = self.session()
        self.assertEqual(radio["status"], "BLOCKED")
        self.assertIn("has no coreutils timeout", radio["reason"])
        self.assertFalse(self.gates.state.get()[1].get("radio_session"))
        self.assertFalse(self.lock().exists())
        pol = rcf.validate_policy(base.policy(radio=self.radio_policy(), bench=BENCH))
        self.assertIn("has no coreutils timeout", " ".join(rcf.bench_radio_problems(pol)))

    def test_the_bench_lock_waits_as_long_as_the_bench_key_says(self):
        self.approve_radio()
        self.validated_round()
        frozen = self.gates.policy()
        frozen["bench"] = {**BENCH, "lock_wait_seconds": 7}
        frozen["radio"]["lock_wait_seconds"] = 0
        self.gates.policy = lambda: frozen
        with patch.object(remote, "take_lock", wraps=remote.take_lock) as take:
            _, radio, _ = self.session()
        self.assertEqual(radio["status"], "PASS", radio)
        self.assertEqual(take.call_args[0][4], 7)

    def test_the_radio_node_reserves_the_bench_host_steps(self):
        checks = [{"id": "r1", "argv": [PY, "x.py", "{port}"], "timeout_seconds": 7200},
                  {"id": "r2", "argv": [PY, "x.py", "{port}"], "timeout_seconds": 7200},
                  {"id": "r3", "argv": [PY, "x.py", "{port}"], "timeout_seconds": 4000}]
        local = base.RadioTests.radio_policy(self, checks=checks, lock_wait_seconds=1800)
        rcf.validate_policy(base.policy(radio=local))  # 20200 s on this machine: within 21300
        on_bench = self.radio_policy(checks=checks)
        with self.assertRaises(ValueError) as caught:  # 18400 + bench lock wait 600 + 2435 + 3 x 300 = 22335 s
            rcf.validate_policy(base.policy(radio=on_bench, bench={**BENCH, "lock_wait_seconds": 600}))
        self.assertIn("bench steps RCF_TEST_BENCH_HOST 2435", str(caught.exception))
        self.assertIn("r1 on the bench host 300", str(caught.exception))
        self.assertIn("by 1035 s", str(caught.exception))
        exact = self.radio_policy(checks=checks[:2] + [{**checks[2], "timeout_seconds": 4000 - 1035}])
        rcf.validate_policy(base.policy(radio=exact, bench={**BENCH, "lock_wait_seconds": 600}))  # exactly 21300 s

    def test_a_failed_check_releases_the_lock_and_keeps_its_log(self):
        self.ready()
        with patch.dict(os.environ, {"RCF_FAKE_RADIO_EXIT": "3"}):
            _, radio, result = self.session()
        self.assertEqual(radio["status"], "FAIL")
        self.assertFalse(result["ready"])
        self.assertIn("Failing radio checks: radio-read (log ", result["detail"])
        self.assertIn("read ok", (self.gates.artifacts / "rounds/1/radio/radio-read/log.txt").read_text(encoding="utf-8"))
        self.assertFalse(self.lock().exists())

    def test_a_check_that_changes_the_bench_checkout_fails(self):
        self.ready()
        with patch.dict(os.environ, {"RCF_FAKE_RADIO_DIRTY": "1"}):
            _, radio, result = self.session()
        self.assertEqual(radio["status"], "FAIL")
        self.assertIn("changed the bench checkout", radio["reason"])
        self.assertFalse(result["ready"])
        self.assertFalse(self.lock().exists())

    def test_a_lock_of_another_live_run_blocks_without_using_the_session(self):
        self.ready()
        self.hold_lock("other-run")
        with patch.object(rcf, "run_is_live", return_value=True) as live:
            _, radio, _ = self.session()
        live.assert_called_with("other-run")
        self.assertEqual(radio["status"], "BLOCKED")
        self.assertIn("other-run", radio["reason"])
        self.assertFalse(self.gates.state.get()[1].get("radio_session"))  # the operator may try again
        self.assertIn("other-run", (self.lock() / remote.LOCK_OWNER).read_text(encoding="utf-8"))  # never broken
        self.assertEqual(self.bwrap_calls(), [])

    def test_a_lock_of_an_ended_run_is_removed_and_recorded(self):
        self.ready()
        self.hold_lock("ended-run")
        with patch.object(rcf, "run_is_live", return_value=False):
            _, radio, _ = self.session()
        self.assertEqual(radio["status"], "PASS", radio)
        self.assertEqual(self.saved()["bench_lock_stale_removed"], ["ended-run"])
        self.assertFalse(self.lock().exists())

    def test_the_job_of_the_stale_lock_is_cleaned_and_recorded(self):
        self.ready()
        folder = self.lock().parent / "ended-run-1"
        folder.mkdir()
        (folder / "JOB.json").write_text("{}", encoding="utf-8")
        self.lock().mkdir()  # the owner file names the job ended-run-1
        (self.lock() / remote.LOCK_OWNER).write_text(json.dumps({"run_id": "ended-run", "job_id": "ended-run-1"}) + "\n",
                                                     encoding="utf-8")
        with patch.object(rcf, "run_is_live", return_value=False):
            _, radio, _ = self.session()
        self.assertEqual(radio["status"], "PASS", radio)
        self.assertEqual(self.saved()["bench_job_stale_removed"], ["ended-run-1"])
        self.assertFalse(folder.exists())

    def test_the_job_of_an_ended_run_is_removed_at_the_radio_check_too(self):
        self.ready()
        folder = self.lock().parent / "ended-run-1"
        folder.mkdir()
        (folder / "JOB.json").write_text(json.dumps({"job_id": "ended-run-1", "run_id": "ended-run"}), encoding="utf-8")
        with patch.object(rcf, "run_is_live", side_effect=lambda run: run != "ended-run"):
            _, radio, _ = self.session()
        self.assertEqual(radio["status"], "PASS", radio)
        self.assertEqual(self.saved()["bench_job_orphan_removed"], ["ended-run-1"])
        self.assertFalse(folder.exists())

    def test_an_unreachable_bench_host_blocks(self):
        self.ready()
        self.stub.set_mode("fail")
        _, radio, _ = self.session()
        self.assertEqual(radio["status"], "BLOCKED")
        self.assertIn("SSH connection to the bench host failed", radio["reason"])
        self.assertFalse(self.gates.state.get()[1].get("radio_session"))

    def test_a_bench_host_whose_bwrap_cannot_isolate_blocks_and_releases_the_lock(self):
        self.ready()
        with patch.dict(os.environ, {"RCF_FAKE_BWRAP_BROKEN": "1"}):
            _, radio, _ = self.session()
        self.assertEqual(radio["status"], "BLOCKED")
        self.assertIn("cannot isolate devices", radio["reason"])
        self.assertFalse(self.gates.state.get()[1].get("radio_session"))
        self.assertFalse(self.lock().exists())

    @unittest.skipIf(shutil.which("bwrap"), "this machine has bwrap")
    def test_a_bench_host_without_bwrap_fails_closed(self):
        self.ready()
        (self.root / "bench-tools" / "bwrap").unlink()
        _, radio, _ = self.session()
        self.assertEqual(radio["status"], "BLOCKED")
        self.assertIn("has no bubblewrap", radio["reason"])
        self.assertFalse(self.lock().exists())
        self.assertEqual([p.name for p in self.checkouts.iterdir()] if self.checkouts.exists() else [], [])

    def test_a_missing_device_on_the_bench_host_blocks(self):
        self.ready()
        with patch.dict(os.environ, {"RCF_TEST_PORT": "/dev/ttyUSB97"}):
            _, radio, _ = self.session()
        self.assertEqual(radio["status"], "BLOCKED")
        self.assertIn("not attached", radio["reason"])

    def test_the_specification_gate_names_an_unset_bench_variable(self):
        self.start(radio=self.radio_policy(), allow_device_access=False)
        reqs = [{"id": "REQ-1", "spec_refs": ["R1"], "statement": "s", "acceptance": ["a"],
                 "verification": "radio:radio-read"}]
        with patch.dict(os.environ, {"RCF_TEST_BENCH_CHECKOUTS": "relative/path"}):
            result = self.spec(requirements=reqs)
        self.assertEqual((result["status"], result["owner"]), ("STOP", True))
        self.assertIn("RCF_TEST_BENCH_CHECKOUTS is not set to an absolute path", " ".join(result["problems"]))
        self.assertNotIn("relative/path", json.dumps(result))

    def test_the_clone_is_reset_to_exactly_the_commit(self):
        self.ready()
        place = rcf.bench_radio(self.gates.policy(), rcf.radios(self.gates.policy())[0])
        commit = self.gates.head()
        self.assertEqual(rcf.sync_bench_checkout(self.gates.cwd, place.alias, place.checkouts, "p", commit), "")
        clone = self.checkouts / "p"
        (clone / "remote_check.py").write_text("changed", encoding="utf-8")
        (clone / "stray.txt").write_text("x", encoding="utf-8")
        (clone / ".git" / "hooks" / "reference-transaction").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        (clone / ".git" / "hooks" / "reference-transaction").chmod(0o755)  # never runs: hooks are off there
        self.assertEqual(rcf.sync_bench_checkout(self.gates.cwd, place.alias, place.checkouts, "p", commit), "")
        self.assertEqual((clone / "remote_check.py").read_text(encoding="utf-8"), CHECK_SCRIPT)
        self.assertFalse((clone / "stray.txt").exists())
        self.assertEqual(sorted(p.name for p in self.checkouts.iterdir()), ["p"])  # the bundle is gone
        self.assertEqual(rcf.sync_bench_checkout(self.gates.cwd, place.alias, place.checkouts, "p", "0" * 40),
                         "the checkout is not at the expected commit")

    def test_preflight_probes_each_bench_host_once(self):
        pol = rcf.validate_policy(base.policy(radios=[{"id": "a", **self.radio_policy()},
                                                      {"id": "b", **self.radio_policy(
            port_env="RCF_TEST_PORT_B", checks=[{"id": "b-read", "argv": [PY, "remote_check.py", "{port}", "{out}"]}])}],
                                              bench=BENCH))
        self.assertEqual(rcf.bench_radio_problems(pol), [])
        self.assertEqual(len([c for c in self.stub.calls() if c["command"] == "true"]), 1)
        self.stub.set_mode("fail")
        self.assertEqual(rcf.bench_radio_problems(pol),
                         ["Radio `a` on the bench host: the host in RCF_TEST_BENCH_HOST does not answer over SSH",
                          "Radio `b` on the bench host: the host in RCF_TEST_BENCH_HOST does not answer over SSH"])
        self.stub.set_mode("ok")
        with patch.dict(os.environ, {"RCF_FAKE_BWRAP_BROKEN": "1"}):
            self.assertIn("cannot isolate devices", rcf.bench_radio_problems(pol)[0])
        with patch.dict(os.environ, {"RCF_TEST_BENCH_HOST": ""}):
            calls = len(self.stub.calls())
            self.assertEqual(rcf.bench_radio_problems(pol), [])  # no host set: the specification gate reports it
            self.assertEqual(len(self.stub.calls()), calls)
        with patch.dict(os.environ, {"RCF_TEST_BENCH_HOST": "-oProxyCommand=x"}):
            self.assertIn("RCF_TEST_BENCH_HOST is not set to an SSH host alias", rcf.bench_radio_problems(pol)[0])

    def test_a_local_policy_needs_no_bench_host(self):
        pol = rcf.validate_policy(base.policy(radio=base.RadioTests.radio_policy(self)))
        self.stub.set_mode("fail")
        self.assertEqual(rcf.bench_radio_problems(pol), [])
        self.assertEqual(self.stub.calls(), [])


FAKE_ARCHON = (
    "import json, os, sys\n"
    "with open(os.environ['RCF_FAKE_ARCHON_LOG'], 'a') as f:\n"
    "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
    "sys.stdout.write(os.environ['RCF_FAKE_ARCHON_OUT'])\n"
    "sys.exit(int(os.environ.get('RCF_FAKE_ARCHON_EXIT', '0')))\n")


class RunIsLiveTests(unittest.TestCase):
    """The liveness check for stale bench locks: only a run Archon reports as ended is not live."""
    RUN = "0f1e2d3c-aaaa-bbbb-cccc-000000000001"

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="rcf-live-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        script = self.root / "archon.py"
        script.write_text(FAKE_ARCHON, encoding="utf-8")
        self.log = self.root / "calls.jsonl"
        env = patch.dict(os.environ, {"ARCHON_CLI_COMMAND": json.dumps([PY, str(script)]),
                                      "RCF_FAKE_ARCHON_LOG": str(self.log)})
        env.start()
        self.addCleanup(env.stop)

    def live(self, out, exit_code=0, run_id=RUN):
        if not isinstance(out, str):
            out = json.dumps(out)
        with patch.dict(os.environ, {"RCF_FAKE_ARCHON_OUT": out, "RCF_FAKE_ARCHON_EXIT": str(exit_code)}):
            return rcf.run_is_live(run_id)

    def test_running_paused_and_pending_runs_are_live(self):
        for status in ("running", "paused", "pending"):
            self.assertTrue(self.live({"id": self.RUN, "status": status}), status)
        self.assertEqual(json.loads(self.log.read_text().splitlines()[0]), ["workflow", "get", self.RUN, "--json"])

    def test_ended_runs_are_not_live(self):
        for status in ("completed", "failed", "cancelled"):
            self.assertFalse(self.live({"id": self.RUN, "status": status}), status)

    def test_a_run_this_install_does_not_know_is_not_live(self):
        self.assertFalse(self.live({"ok": False, "runId": self.RUN, "error": "not_found"}, exit_code=1))

    def test_every_doubt_counts_as_live(self):
        self.assertTrue(self.live({"id": self.RUN, "status": "something-new"}))
        self.assertTrue(self.live({"id": "another-run", "status": "completed"}))
        self.assertTrue(self.live({"status": "completed"}))
        self.assertTrue(self.live("not json"))
        self.assertTrue(self.live("[]"))
        self.assertTrue(self.live({"ok": False, "error": "database locked"}, exit_code=1))
        self.assertTrue(self.live({"ok": False, "runId": "another-run", "error": "not_found"}, exit_code=1))
        self.assertTrue(self.live({"id": self.RUN, "status": "completed"}, exit_code=1))

    def test_a_malformed_run_id_is_live_and_archon_is_not_asked(self):
        for run_id in ("", "a b", "-x", "a/b", "x" * 101, None):
            self.assertTrue(self.live({"id": run_id, "status": "completed"}, run_id=run_id), run_id)
        self.assertFalse(self.log.exists())

    def test_an_archon_that_does_not_run_counts_as_live(self):
        with patch.dict(os.environ, {"ARCHON_CLI_COMMAND": json.dumps([str(self.root / "missing")])}):
            self.assertTrue(rcf.run_is_live(self.RUN))
        with patch.dict(os.environ, {"ARCHON_CLI_COMMAND": "not json"}):
            self.assertTrue(rcf.run_is_live(self.RUN))


if __name__ == "__main__":
    unittest.main()
