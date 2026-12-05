#!/usr/bin/env python3
"""Apply a project's VM tools file (a WinGet configuration) to the bench VM and record its fingerprint.

    python3 tools/bench_vm_tools.py path/to/tools.winget.yaml [--timeout-seconds 10800]

Runs outside workflows, started by the owner or a coordinating session, never during a bench job (docs/bench.md,
"VM tools"). The rcf-bench gate only checks the fingerprint this tool records. Steps:

1. take the bench lock (it refuses when a batch or another run holds it, and it never breaks a lock);
2. snapshot the VM disk-only as pre_tools_<12 hex of the file's SHA256>;
3. copy the file and a runner script into the VM through the QEMU guest agent;
4. register and start a one-off scheduled task as the VM user (highest run level, interactive logon) that runs
   `winget configure --enable`, then `winget configure -f <file>` (once more when the first run fails), then
   `winget configure test -f <file>`;
5. poll the task until it writes its exit code; on 0 write <sha256>.applied in the fingerprint folder, else print the
   log tail and fail;
6. print the output of `winget configure test` (the task runs it after a successful configure: exit 0 means every unit
   of the file is in its wanted state; a non-zero exit writes no fingerprint) and snapshot the VM as tools_<12 hex>.

Settings are flags that default to the bench host settings of the gates: FACTORY_BENCH_HOST, FACTORY_BENCH_VM,
FACTORY_BENCH_LIBVIRT_URI, FACTORY_BENCH_JOBS, FACTORY_BENCH_VM_TOOLS_DIR, and FACTORY_BENCH_VM_USER (this tool only).
The tool only records the fingerprint. It does not resolve conflicts between the pins of two projects.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timedelta, timezone
import json
import ntpath
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / ".shared"))
import bench  # noqa: E402
import bench_gates  # noqa: E402
import remote  # noqa: E402

VM_USER = re.compile(r"[A-Za-z0-9._-]{1,40}")  # no quote, no space, no backslash: it goes inside single quotes
DEFAULT_TIMEOUT = 3 * 3600
POLL_SECONDS = 30
SNAPSHOT_SECONDS = 1800
CHUNK_BYTES = 24 * 1024
LOG_TAIL_LINES = 40
LOG_TAIL_CHARS = 4000
ENDED_POLLS = 3  # polls in a row that find the task not running and no exit code: it ended without one
LOCK_PURPOSE = "vm-tools"


class ToolsError(ValueError):
    """A step failed. The text says which one, and what to do."""


# -- pure parts

def short(sha: str) -> str:
    return bench.fingerprint_name(sha)[:12]


def snapshot_names(sha: str) -> tuple[str, str]:
    """(before, after): pre_tools_<12 hex> and tools_<12 hex>."""
    return "pre_tools_" + short(sha), "tools_" + short(sha)


def guest_paths(folder: str, sha: str) -> dict[str, str]:
    """Windows paths in the VM for one tools file. `folder` is the fingerprint folder; the files go in the `tools`
    folder next to it."""
    folder = bench.vm_tools_dir(folder)
    tools = ntpath.join(ntpath.dirname(folder), "tools")
    stem = ntpath.join(tools, short(sha))
    return {"fingerprints": folder, "tools": tools, "config": stem + ".yaml", "runner": stem + ".ps1",
            "log": stem + ".log", "test": stem + ".test.txt", "code": stem + ".exit",
            "applied": ntpath.join(folder, bench.fingerprint_name(sha))}


def task_name(sha: str) -> str:
    return "RcfBenchVmTools" + short(sha)


def check_user(user: Any) -> str:
    if not isinstance(user, str) or not VM_USER.fullmatch(user):
        raise ToolsError("The VM user must be a local account name of [A-Za-z0-9._-], at most 40 characters")
    return user


def runner_text(paths: dict[str, str]) -> str:
    """The PowerShell file the scheduled task runs. It writes the log, then (when the configure worked) the output of
    `winget configure test`, and the exit code last (the helper polls for it). The code is the configure's, or the test's
    when the configure worked: 0 means every unit of the file is in its wanted state. `winget configure --enable` takes no other argument; it may fail right after it enabled the
    feature, so the configure runs once more when it fails."""
    if any("'" in value or '"' in value for value in paths.values()):
        raise ToolsError("A path in the VM must not hold a quote")
    lines = [
        "$ErrorActionPreference = 'Continue'",
        "$log = '" + paths["log"] + "'",
        "$test = '" + paths["test"] + "'",
        "$code = '" + paths["code"] + "'",
        "$cfg = '" + paths["config"] + "'",
        "Remove-Item -LiteralPath $log, $test, $code -ErrorAction SilentlyContinue",
        "function Say($text) { $text | Out-File -FilePath $log -Append -Encoding utf8 }",
        "Say '== winget configure --enable'",
        "& winget configure --enable *>&1 | Out-File -FilePath $log -Append -Encoding utf8",
        "Say '== winget configure'",
        "& winget configure -f $cfg --accept-configuration-agreements --disable-interactivity *>&1 | "
        "Out-File -FilePath $log -Append -Encoding utf8",
        "$exit = $LASTEXITCODE",
        "if ($exit -ne 0) {",
        "  Say '== winget configure, second try'",
        "  & winget configure -f $cfg --accept-configuration-agreements --disable-interactivity *>&1 | "
        "Out-File -FilePath $log -Append -Encoding utf8",
        "  $exit = $LASTEXITCODE",
        "}",
        "if ($exit -eq 0) {",
        "  & winget configure test -f $cfg --accept-configuration-agreements --disable-interactivity *>&1 | "
        "Out-File -FilePath $test -Encoding utf8",
        "  $exit = $LASTEXITCODE",
        "}",
    ]
    lines.append("Set-Content -LiteralPath $code -Value $exit -Encoding ascii")
    return "\r\n".join(lines) + "\r\n"


def prepare_script(paths: dict[str, str]) -> str:
    return ("$ErrorActionPreference = 'Stop'; New-Item -ItemType Directory -Force -Path '" + paths["tools"] + "' | Out-Null; "
            "New-Item -ItemType Directory -Force -Path '" + paths["fingerprints"] + "' | Out-Null")


def verify_script(path: str) -> str:
    return "$ErrorActionPreference = 'Stop'; (Get-FileHash -Algorithm SHA256 -LiteralPath '" + path + "').Hash.ToLower()"


def register_script(paths: dict[str, str], user: str, name: str) -> str:
    """Register the one-off task and start it. No double quote in the text: the guest agent quotes each argument."""
    check_user(user)
    return ("$ErrorActionPreference = 'Stop'; "
            "$a = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-NoProfile -ExecutionPolicy Bypass -File "
            + paths["runner"] + "'; "
            "$p = New-ScheduledTaskPrincipal -UserId '" + user + "' -LogonType Interactive -RunLevel Highest; "
            "Register-ScheduledTask -TaskName '" + name + "' -Action $a -Principal $p -Force | Out-Null; "
            "Start-ScheduledTask -TaskName '" + name + "'")


def poll_script(paths: dict[str, str], name: str) -> str:
    return ("$ErrorActionPreference = 'Stop'; $t = @(Get-ScheduledTask | Where-Object { $_.TaskName -eq '" + name + "' }); "
            "$c = if (Test-Path -LiteralPath '" + paths["code"] + "') { (Get-Content -LiteralPath '" + paths["code"]
            + "' -Raw).Trim() } else { '' }; "
            "[pscustomobject]@{found = ($t.Count -gt 0); State = $(if ($t.Count -gt 0) { $t[0].State.ToString() } else { '' }); "
            "Code = $c} | ConvertTo-Json -Compress")


def tail_script(path: str) -> str:
    return ("$ErrorActionPreference = 'Stop'; if (Test-Path -LiteralPath '" + path + "') { Get-Content -LiteralPath '" + path
            + "' -Tail " + str(LOG_TAIL_LINES) + " | Out-String } else { 'no log' }")


def cleanup_script(name: str) -> str:
    return ("$ErrorActionPreference = 'SilentlyContinue'; Unregister-ScheduledTask -TaskName '" + name
            + "' -Confirm:$false")


def record_script(paths: dict[str, str], sha: str) -> str:
    return ("$ErrorActionPreference = 'Stop'; New-Item -ItemType Directory -Force -Path '" + paths["fingerprints"]
            + "' | Out-Null; Set-Content -LiteralPath '" + paths["applied"] + "' -Value '" + sha + "' -Encoding ascii")


def parse_poll(text: str) -> dict[str, Any]:
    try:
        found = json.loads(text)
    except ValueError:
        raise ToolsError("The task status is not JSON") from None
    if (not isinstance(found, dict) or not isinstance(found.get("found"), bool) or not isinstance(found.get("State"), str)
            or not isinstance(found.get("Code"), str)):
        raise ToolsError("The task status is malformed")
    return found


# -- the VM

class Vm:
    """One bench VM through virsh on the bench host. Subclass of the gates' class for the guest agent calls, so the
    helper and the gates talk to the guest the same way."""
    def __init__(self, alias: str, domain: str, uri: str | None, clock: Callable[[], datetime] | None = None,
                 pause: Callable[[float], None] = time.sleep):
        self.alias, self.domain, self.uri = remote.check_alias(alias), domain, uri
        if not remote.NAME.fullmatch(domain):
            raise ToolsError("The VM name must be a libvirt domain name of [A-Za-z0-9._-]")
        if uri is not None and not bench_gates.LIBVIRT_URI.fullmatch(uri):
            raise ToolsError("The libvirt URI must look like qemu:///system")
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.sleep = pause

        class Gates(bench_gates.BenchGates):  # no checkout, no run: only virsh and the guest calls are used
            def __init__(inner) -> None:  # noqa: N805
                pass

            def virsh(inner, policy: dict[str, Any], *args: str, timeout: int = bench_gates.PROBE_SECONDS) -> dict[str, Any]:  # noqa: N805
                return remote.run(self.alias, ["virsh", *(["-c", self.uri] if self.uri else []), *args], timeout)

            def pause(inner, seconds: float) -> None:  # noqa: N805
                self.sleep(seconds)

        self.gates = Gates()
        self.gates.clock = self.clock

    def state(self) -> str | None:
        return self.gates.domstate({}, self.domain)

    def snapshot_exists(self, name: str) -> bool:
        got = self.gates.virsh({}, "snapshot-list", self.domain, "--name", timeout=60)
        if got["exit_code"] != 0:
            raise ToolsError("Listing the VM snapshots failed")
        return name in got["stdout"].split()

    def snapshot(self, name: str, quiesce: bool) -> None:
        args = ["snapshot-create-as", self.domain, name, "--disk-only", "--atomic", *(["--quiesce"] if quiesce else [])]
        if self.gates.virsh({}, *args, timeout=SNAPSHOT_SECONDS)["exit_code"] != 0:
            raise ToolsError("Taking the VM snapshot " + name + " failed")

    def powershell(self, script: str, seconds: int = 300) -> str:
        try:
            return self.gates.guest_powershell({}, self.domain, script, self.clock() + timedelta(seconds=seconds))
        except bench_gates.GuestError as exc:
            raise ToolsError("A command in the VM failed: " + str(exc)) from None

    def write_file(self, path: str, data: bytes) -> None:
        """guest-file-open, guest-file-write in chunks (base64), guest-file-close."""
        try:
            handle = self.gates.guest({}, self.domain, {"execute": "guest-file-open", "arguments": {"path": path, "mode": "wb"}})
            if type(handle) is not int:
                raise ToolsError("The guest agent gave no file handle")
            try:
                for start in range(0, max(len(data), 1), CHUNK_BYTES):
                    chunk = base64.b64encode(data[start:start + CHUNK_BYTES]).decode("ascii")
                    self.gates.guest({}, self.domain, {"execute": "guest-file-write",
                                                       "arguments": {"handle": handle, "buf-b64": chunk}})
            finally:
                self.gates.guest({}, self.domain, {"execute": "guest-file-close", "arguments": {"handle": handle}})
        except bench_gates.GuestError as exc:
            raise ToolsError("Copying a file into the VM failed: " + str(exc)) from None


# -- the run

def apply(vm: Any, config: Path, folder: str, user: str, timeout: int, say: Callable[[str], None] = print,
          clock: Callable[[], float] = time.monotonic, pause: Callable[[float], None] = time.sleep) -> int:
    """The steps after the lock. Returns the exit code: 0 only when the apply succeeded, the fingerprint is written and
    both snapshots exist."""
    data = config.read_bytes()
    sha = bench.file_sha256(config)
    paths = guest_paths(folder, sha)
    before, after = snapshot_names(sha)
    user, name = check_user(user), task_name(sha)
    state = vm.state()
    if state != "running":
        raise ToolsError("The VM is not running (" + str(state) + "): start it, wait for the guest agent, and run this again")
    if vm.snapshot_exists(before):
        say("Snapshot " + before + " exists from an earlier try; it stays the way back.")
    else:
        vm.snapshot(before, quiesce=True)
        say("Snapshot " + before + " taken.")
    vm.powershell(prepare_script(paths))
    vm.write_file(paths["config"], data)
    vm.write_file(paths["runner"], runner_text(paths).encode("utf-8"))
    if vm.powershell(verify_script(paths["config"])).strip() != sha:
        raise ToolsError("The copy of the tools file in the VM does not match its SHA256")
    say("Copied the tools file (" + sha + ") into the VM.")
    vm.powershell(register_script(paths, user, name))
    say("Started the one-off task " + name + " as " + user + ". Waiting up to " + str(timeout) + " seconds.")
    deadline, ended, result = clock() + timeout, 0, None
    try:
        while result is None:
            status = parse_poll(vm.powershell(poll_script(paths, name)))
            if status["Code"]:
                result = status["Code"]
                break
            ended = ended + 1 if status["State"] not in ("Running", "Queued") else 0
            if ended >= ENDED_POLLS:
                raise ToolsError("The task ended without an exit code. Is " + user + " logged on? The task runs only then")
            if clock() >= deadline:
                raise ToolsError("The task did not finish within " + str(timeout) + " seconds (--timeout-seconds)")
            pause(POLL_SECONDS)
    finally:
        try:
            vm.powershell(cleanup_script(name), 120)
        except ToolsError:
            say("Warning: the task " + name + " is still registered in the VM.")
    report = vm.powershell("$ErrorActionPreference = 'Stop'; if (Test-Path -LiteralPath '" + paths["test"]
                           + "') { Get-Content -LiteralPath '" + paths["test"] + "' | Out-String } else { '' }")
    if report.strip():
        say("winget configure test:\n" + report.strip()[:LOG_TAIL_CHARS])
    if result.strip() != "0":
        say("winget configure failed (exit code " + result.strip()[:20] + "). End of the log:\n"
            + vm.powershell(tail_script(paths["log"])).strip()[-LOG_TAIL_CHARS:])
        say("No fingerprint written. Snapshot " + before + " is the way back.")
        return 1
    vm.powershell(record_script(paths, sha))
    say("Recorded " + paths["applied"] + ".")
    try:
        vm.snapshot(after, quiesce=True)
    except ToolsError as exc:
        say(str(exc) + ". The tools are applied and the fingerprint is written.")
        return 1
    say("Snapshot " + after + " taken. Applied " + str(config.name) + " (" + sha + ").")
    return 0


def parse_args(argv: list[str], environ: dict[str, str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Apply a VM tools file (WinGet configuration) to the bench VM.")
    parser.add_argument("config", type=Path, help="the tools file (the policy's vm_tools file in the target checkout)")
    parser.add_argument("--host", default=environ.get("FACTORY_BENCH_HOST"), help="SSH alias of the bench host (FACTORY_BENCH_HOST)")
    parser.add_argument("--vm", default=environ.get("FACTORY_BENCH_VM"), help="libvirt domain name (FACTORY_BENCH_VM)")
    parser.add_argument("--libvirt-uri", default=environ.get("FACTORY_BENCH_LIBVIRT_URI") or None,
                        help="libvirt URI (FACTORY_BENCH_LIBVIRT_URI)")
    parser.add_argument("--vm-user", default=environ.get("FACTORY_BENCH_VM_USER"),
                        help="the VM account the task runs as (FACTORY_BENCH_VM_USER)")
    parser.add_argument("--tools-dir", default=environ.get(bench.VM_TOOLS_DIR_ENV),
                        help="Windows folder of the fingerprints in the VM (" + bench.VM_TOOLS_DIR_ENV + ")")
    parser.add_argument("--jobs", default=environ.get("FACTORY_BENCH_JOBS"),
                        help="jobs folder on the bench host, for the bench lock (FACTORY_BENCH_JOBS)")
    parser.add_argument("--timeout-seconds", type=int, default=DEFAULT_TIMEOUT, help="how long the apply may take (default 3 hours)")
    args = parser.parse_args(argv)
    for flag, value in (("--host", args.host), ("--vm", args.vm), ("--vm-user", args.vm_user), ("--tools-dir", args.tools_dir),
                        ("--jobs", args.jobs)):
        if not value or not str(value).strip():
            parser.error(flag + " is needed (a flag, or its FACTORY_BENCH_* setting)")
    if not 60 <= args.timeout_seconds <= 86400:
        parser.error("--timeout-seconds must be 60..86400")
    return args


def main(argv: list[str] | None = None, environ: dict[str, str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv, dict(os.environ) if environ is None else environ)
    try:
        if not args.config.is_file() or args.config.is_symlink():
            raise ToolsError("The tools file is not a regular file: " + str(args.config))
        bench.vm_tools_dir(args.tools_dir)
        check_user(args.vm_user)
        sha = bench.file_sha256(args.config)
        alias, jobs = remote.check_alias(args.host.strip()), remote.check_path(args.jobs.strip()).rstrip("/")
        vm = Vm(alias, args.vm.strip(), args.libvirt_uri)
        run_id = "vm-tools-" + short(sha) + "-" + str(os.getpid())
        owner = {"run_id": run_id, "job_id": None, "purpose": LOCK_PURPOSE,
                 "taken_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        # Never breaks a lock: a holder always counts as live. A stale lock is the owner's to remove.
        got = remote.try_lock(alias, jobs, owner, lambda _run: True)
        if not got["taken"]:
            raise ToolsError("The bench is in use (lock held by " + str(got["holder"] or "another run")
                             + "): a batch or a radio check runs. Run this again when it ends")
        try:
            return apply(vm, args.config, args.tools_dir.strip(), args.vm_user, args.timeout_seconds)
        finally:
            if not remote.release_lock(alias, jobs, run_id):
                print("Warning: the bench lock was not released; remove it by hand when no run uses the bench.", file=sys.stderr)
    except ValueError as exc:  # ToolsError, and the checks of remote and bench
        print("rcf bench_vm_tools: " + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
