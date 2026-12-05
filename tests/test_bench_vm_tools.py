"""The VM tools helper (tools/bench_vm_tools.py, docs/bench-agent.md). Fake VM and fake clock: no network, no SSH.
Package ids and paths are invented."""
from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))
import bench_vm_tools as tools  # noqa: E402

CONFIG = """# a configuration
properties:
  configurationVersion: 0.2.0
  resources:
    - resource: Microsoft.WinGet.DSC/WinGetPackage
      id: first-resource
      directives:
        description: Install Git
      settings:
        id: Example.Git
        source: winget
    - resource: Microsoft.WinGet.DSC/WinGetPackage
      id: second-resource
      settings:
        id: "Example.Tool"   # a comment
        version: 1.2.3
    - resource: Microsoft.WinGet.DSC/WinGetPackage
      settings:
        id: Example.Git
"""
FOLDER = "C:\\BenchTools\\applied"


class FakeVm:
    """Records every call. exit: the exit code the task writes; ended: polls that find no code before it appears."""
    def __init__(self, exit="0", running="running", polls=1, states=None, snapshots=None, fail_on=None, snapshot_fails=None):
        self.exit, self.running, self.polls = exit, running, polls
        self.states = states or ["Running"]
        self.snapshots = set(snapshots or [])
        self.calls: list[tuple] = []
        self.files: dict[str, bytes] = {}
        self.fail_on, self.snapshot_fails = fail_on, snapshot_fails
        self.sha = None

    def state(self):
        return self.running

    def snapshot_exists(self, name):
        return name in self.snapshots

    def snapshot(self, name, quiesce):
        self.calls.append(("snapshot", name, quiesce))
        if name == self.snapshot_fails:
            raise tools.ToolsError("Taking the VM snapshot " + name + " failed")
        self.snapshots.add(name)

    def write_file(self, path, data):
        self.calls.append(("write", path))
        self.files[path] = data

    def powershell(self, script, seconds=300):
        assert '"' not in script, script
        self.calls.append(("ps", script))
        if self.fail_on and self.fail_on in script:
            raise tools.ToolsError("A command in the VM failed: x")
        if "Get-FileHash" in script:
            return self.sha + "\r\n"
        if "Get-ScheduledTask" in script:
            self.polls -= 1
            state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            code = self.exit if self.polls <= 0 else ""
            return json.dumps({"found": True, "State": state, "Code": code})
        if ".test.txt" in script:
            return "Unit Example.Git: in the wanted state\r\n"
        if "-Tail" in script:
            return "winget said: the package failed\r\n"
        return ""


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def pause(self, seconds):
        self.now += seconds


class PureTests(unittest.TestCase):
    def test_snapshot_names_hold_the_first_12_hex(self):
        sha = "0123456789abcdef" * 4
        self.assertEqual(tools.snapshot_names(sha), ("pre_tools_0123456789ab", "tools_0123456789ab"))
        with self.assertRaises(ValueError):
            tools.snapshot_names(sha.upper())

    def test_guest_paths(self):
        sha = "0123456789abcdef" * 4
        paths = tools.guest_paths(FOLDER + "\\", sha)
        self.assertEqual(paths["tools"], "C:\\BenchTools\\tools")
        self.assertEqual(paths["config"], "C:\\BenchTools\\tools\\0123456789ab.yaml")
        self.assertEqual(paths["applied"], FOLDER + "\\" + sha + ".applied")
        self.assertEqual(tools.guest_paths("C:\\applied", sha)["tools"], "C:\\tools")
        with self.assertRaises(ValueError):
            tools.guest_paths("C:\\a b", sha)

    def test_no_script_text_for_the_command_line_has_a_double_quote(self):
        sha = "ab" * 32
        paths = tools.guest_paths(FOLDER, sha)
        for text in (tools.prepare_script(paths), tools.verify_script(paths["config"]),
                     tools.register_script(paths, "bench.user", tools.task_name(sha)),
                     tools.poll_script(paths, tools.task_name(sha)), tools.tail_script(paths["log"]),
                     tools.cleanup_script(tools.task_name(sha)), tools.record_script(paths, sha)):
            self.assertNotIn('"', text)
            self.assertNotIn("\n", text)

    def test_the_register_script_is_highest_and_interactive_for_the_user(self):
        sha = "ab" * 32
        text = tools.register_script(tools.guest_paths(FOLDER, sha), "bench.user", tools.task_name(sha))
        self.assertIn("-UserId 'bench.user' -LogonType Interactive -RunLevel Highest", text)
        self.assertIn("Start-ScheduledTask -TaskName 'RcfBenchVmTools" + sha[:12] + "'", text)

    def test_a_user_with_a_quote_or_space_is_refused(self):
        for bad in ("a b", "a'b", 'a"b', "a\\b", "", None, "x" * 41):
            with self.assertRaises(ValueError):
                tools.check_user(bad)

    def test_the_runner_enables_alone_then_configures_and_retries_once(self):
        sha = "ab" * 32
        text = tools.runner_text(tools.guest_paths(FOLDER, sha))
        self.assertIn("& winget configure --enable *>&1", text)
        self.assertEqual(text.count("winget configure -f"), 2)
        self.assertIn("& winget configure test -f $cfg --accept-configuration-agreements --disable-interactivity", text)
        self.assertLess(text.index("configure -f"), text.index("configure test"))  # the test follows the configure
        self.assertIn("if ($exit -eq 0) {", text)  # only after a configure that worked
        self.assertTrue(text.rstrip().splitlines()[-1].startswith("Set-Content -LiteralPath $code"))  # the code comes last


class ApplyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = Path(temp.name) / "tools.yaml"
        self.config.write_text(CONFIG, encoding="utf-8")
        self.sha = hashlib.sha256(self.config.read_bytes()).hexdigest()
        self.said: list[str] = []
        self.clock = Clock()

    def run_apply(self, vm, timeout=600, user="bench.user"):
        vm.sha = self.sha
        return tools.apply(vm, self.config, FOLDER, user, timeout, say=self.said.append, clock=self.clock, pause=self.clock.pause)

    def scripts(self, vm):
        return [c[1] for c in vm.calls if c[0] == "ps"]

    def test_success_snapshots_copies_runs_records_and_snapshots_again(self):
        vm = FakeVm(polls=3)
        self.assertEqual(self.run_apply(vm), 0)
        self.assertEqual(vm.calls[0], ("snapshot", "pre_tools_" + self.sha[:12], True))
        self.assertEqual(vm.calls[-1], ("snapshot", "tools_" + self.sha[:12], True))
        paths = tools.guest_paths(FOLDER, self.sha)
        self.assertEqual(vm.files[paths["config"]], self.config.read_bytes())
        self.assertIn("winget configure --enable", vm.files[paths["runner"]].decode())
        scripts = self.scripts(vm)
        record = [s for s in scripts if "Set-Content" in s]
        self.assertEqual(len(record), 1)
        self.assertIn(self.sha + ".applied", record[0])
        self.assertTrue(any("Register-ScheduledTask" in s for s in scripts))
        self.assertTrue(any("Unregister-ScheduledTask" in s for s in scripts))  # the one-off task is removed
        self.assertEqual(sum("Get-ScheduledTask" in s for s in scripts), 3)
        self.assertIn("winget configure test:\nUnit Example.Git: in the wanted state", "\n".join(self.said))
        self.assertEqual(self.clock.now, 2 * tools.POLL_SECONDS)

    def test_the_fingerprint_is_written_after_the_exit_code_and_before_the_second_snapshot(self):
        vm = FakeVm()
        self.run_apply(vm)
        order = [("snapshot" if c[0] == "snapshot" else "record" if "Set-Content" in c[1] else
                  "poll" if "Get-ScheduledTask" in c[1] else "ps") for c in vm.calls]
        self.assertLess(order.index("poll"), order.index("record"))
        self.assertLess(order.index("record"), len(order) - 1)
        self.assertEqual(order[-1], "snapshot")

    def test_a_failed_apply_prints_the_log_tail_and_writes_no_fingerprint_and_no_second_snapshot(self):
        vm = FakeVm(exit="1")
        self.assertEqual(self.run_apply(vm), 1)
        self.assertFalse(any("Set-Content" in s for s in self.scripts(vm)))
        self.assertEqual([c[1] for c in vm.calls if c[0] == "snapshot"], ["pre_tools_" + self.sha[:12]])
        text = "\n".join(self.said)
        self.assertIn("winget said: the package failed", text)
        self.assertIn("exit code 1", text)

    def test_the_task_that_never_writes_a_code_fails_at_the_timeout_and_is_removed(self):
        vm = FakeVm(polls=10 ** 6)
        with self.assertRaises(tools.ToolsError) as caught:
            self.run_apply(vm, timeout=100)
        self.assertIn("did not finish within 100 seconds", str(caught.exception))
        self.assertTrue(any("Unregister-ScheduledTask" in s for s in self.scripts(vm)))
        self.assertFalse(any("Set-Content" in s for s in self.scripts(vm)))

    def test_a_task_that_ended_without_a_code_fails(self):
        vm = FakeVm(polls=10 ** 6, states=["Ready"])
        with self.assertRaises(tools.ToolsError) as caught:
            self.run_apply(vm)
        self.assertIn("ended without an exit code", str(caught.exception))
        self.assertIn("logged on", str(caught.exception))

    def test_a_vm_that_is_not_running_is_refused_before_any_change(self):
        vm = FakeVm(running="shut off")
        with self.assertRaises(tools.ToolsError):
            self.run_apply(vm)
        self.assertEqual(vm.calls, [])

    def test_a_snapshot_from_an_earlier_try_is_reused(self):
        vm = FakeVm(snapshots=["pre_tools_" + self.sha[:12]])
        self.assertEqual(self.run_apply(vm), 0)
        self.assertEqual([c[1] for c in vm.calls if c[0] == "snapshot"], ["tools_" + self.sha[:12]])

    def test_a_failed_first_snapshot_stops_before_the_copy(self):
        vm = FakeVm(snapshot_fails="pre_tools_" + self.sha[:12])
        with self.assertRaises(tools.ToolsError):
            self.run_apply(vm)
        self.assertFalse(vm.files)

    def test_a_failed_second_snapshot_keeps_the_fingerprint_but_fails(self):
        vm = FakeVm(snapshot_fails="tools_" + self.sha[:12])
        self.assertEqual(self.run_apply(vm), 1)
        self.assertTrue(any("Set-Content" in s for s in self.scripts(vm)))
        self.assertIn("fingerprint is written", "\n".join(self.said))

    def test_a_copy_that_does_not_match_stops_before_the_task(self):
        vm = FakeVm()
        vm.sha = "0" * 64
        with self.assertRaises(tools.ToolsError):
            tools.apply(vm, self.config, FOLDER, "bench.user", 600, say=self.said.append, clock=self.clock, pause=self.clock.pause)
        self.assertFalse(any("Register-ScheduledTask" in s for s in self.scripts(vm)))


class VmWireTests(unittest.TestCase):
    """The calls of Vm through virsh, with remote.run replaced."""
    def make(self, uri=None):
        self.calls = []

        def fake_run(alias, argv, timeout, data=None):
            self.calls.append((alias, argv))
            args = argv[1:] if "-c" not in argv else argv[3:]
            if args[0] == "qemu-agent-command":
                command = json.loads(args[2])["execute"]
                answer = 7 if command == "guest-file-open" else {"count": 1} if command == "guest-file-write" else {}
                return {"exit_code": 0, "stdout": json.dumps({"return": answer}), "stderr": "", "timed_out": False}
            if args[0] == "domstate":
                return {"exit_code": 0, "stdout": "running\n", "stderr": "", "timed_out": False}
            if args[0] == "snapshot-create-as":
                return {"exit_code": 0, "stdout": "", "stderr": "", "timed_out": False}
            return {"exit_code": 1, "stdout": "", "stderr": "", "timed_out": False}

        patcher = patch.object(tools.remote, "run", fake_run)
        patcher.start()
        self.addCleanup(patcher.stop)
        return tools.Vm("bench", "vm1", uri)

    def test_a_file_goes_in_chunks_through_open_write_close(self):
        vm = self.make()
        data = bytes(range(256)) * 200  # 51200 bytes: three chunks
        vm.write_file("C:\\x\\f.yaml", data)
        commands = [json.loads(argv[-1]) for _, argv in self.calls if "qemu-agent-command" in argv]
        self.assertEqual([c["execute"] for c in commands], ["guest-file-open"] + ["guest-file-write"] * 3 + ["guest-file-close"])
        self.assertEqual(commands[0]["arguments"], {"path": "C:\\x\\f.yaml", "mode": "wb"})
        self.assertEqual(b"".join(base64.b64decode(c["arguments"]["buf-b64"]) for c in commands[1:4]), data)
        self.assertTrue(all(c["arguments"]["handle"] == 7 for c in commands[1:]))

    def test_snapshots_are_disk_only_atomic_and_quiesced_with_the_uri(self):
        vm = self.make("qemu:///system")
        vm.snapshot("pre_tools_abc", quiesce=True)
        vm.snapshot("tools_abc", quiesce=False)
        self.assertEqual(self.calls[0][1], ["virsh", "-c", "qemu:///system", "snapshot-create-as", "vm1", "pre_tools_abc",
                                            "--disk-only", "--atomic", "--quiesce"])
        self.assertNotIn("--quiesce", self.calls[1][1])

    def test_a_failed_snapshot_list_is_an_error(self):
        with self.assertRaises(tools.ToolsError):
            self.make().snapshot_exists("x")

    def test_bad_names_are_refused(self):
        with self.assertRaises(ValueError):
            tools.Vm("bench", "vm 1", None)
        with self.assertRaises(ValueError):
            tools.Vm("bench", "vm1", "qemu:///system; rm")


class ArgumentTests(unittest.TestCase):
    def setUp(self):
        quiet = patch.object(sys, "stderr", io.StringIO())
        quiet.start()
        self.addCleanup(quiet.stop)

    ENV = {"FACTORY_BENCH_HOST": "bench", "FACTORY_BENCH_VM": "vm1", "FACTORY_BENCH_JOBS": "/srv/jobs",
           "FACTORY_BENCH_VM_TOOLS_DIR": FOLDER, "FACTORY_BENCH_VM_USER": "bench.user"}

    def test_flags_default_to_the_bench_settings(self):
        args = tools.parse_args(["tools.yaml"], self.ENV)
        self.assertEqual((args.host, args.vm, args.jobs, args.tools_dir, args.vm_user, args.libvirt_uri),
                         ("bench", "vm1", "/srv/jobs", FOLDER, "bench.user", None))
        self.assertEqual(args.timeout_seconds, 3 * 3600)

    def test_flags_override_the_settings(self):
        args = tools.parse_args(["tools.yaml", "--host", "other", "--libvirt-uri", "qemu:///system", "--timeout-seconds", "120"], self.ENV)
        self.assertEqual((args.host, args.libvirt_uri, args.timeout_seconds), ("other", "qemu:///system", 120))

    def test_a_missing_setting_is_an_error(self):
        for key in self.ENV:
            with self.assertRaises(SystemExit):
                tools.parse_args(["tools.yaml"], {k: v for k, v in self.ENV.items() if k != key})

    def test_a_timeout_out_of_range_is_an_error(self):
        for bad in ("59", "86401"):
            with self.assertRaises(SystemExit):
                tools.parse_args(["tools.yaml", "--timeout-seconds", bad], self.ENV)

    def test_a_missing_file_fails_before_any_remote_call(self):
        self.assertEqual(tools.main(["/nonexistent/tools.yaml"], self.ENV), 1)


if __name__ == "__main__":
    unittest.main()
