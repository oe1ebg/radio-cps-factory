"""A stand-in for ssh, for tests of code that calls the bench host. It never opens a network connection.

    with SshStub() as stub:
        remote.run(stub.alias, ["ls", str(stub.root)], 10)

Inside the block a fake `ssh` is first on PATH. It checks the options, the alias and the "--", then runs the one
remote string with `sh -c` on this machine, in the temporary folder stub.root (the "remote root"; absolute paths
below it stand for bench host paths). stub.set_mode("fail") makes every later call fail like a refused connection
(exit 255); stub.set_mode("hang") makes it hang until it is stopped; stub.set_mode("ok") goes back. stub.calls()
lists the remote strings received, in order. A call with wrong arguments exits 2 and is listed with ok False.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any
from unittest.mock import patch

SHARED = Path(__file__).resolve().parents[1] / ".shared"
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))
import remote  # noqa: E402

ALIAS = "bench.example.invalid"

FAKE_SSH = '''#!{python} -I
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
state = os.path.dirname(here)
with open(os.path.join(state, "expect.json"), encoding="utf-8") as f:
    expect = json.load(f)
args = sys.argv[1:]
n = len(expect["options"])
ok = (len(args) == n + 3 and args[:n] == expect["options"] and args[n] == expect["alias"] and args[n + 1] == "--")
with open(os.path.join(state, "calls.jsonl"), "a", encoding="utf-8") as f:
    f.write(json.dumps({{"ok": ok, "args": args, "command": args[-1] if ok else None}}) + "\\n")
if not ok:
    sys.stderr.write("sshstub: unexpected arguments\\n")
    sys.exit(2)
with open(os.path.join(state, "mode"), encoding="utf-8") as f:
    mode = f.read().strip()
if mode == "fail":
    sys.stderr.write("ssh: connect to host stub port 22: Connection refused\\n")
    sys.exit(255)
if mode == "hang":
    while True:
        time.sleep(60)
os.chdir(expect["root"])
os.environ["COPYFILE_DISABLE"] = "1"  # macOS tar: no AppleDouble entries; the bench host runs Linux
os.execv("/bin/sh", ["sh", "-c", args[-1]])
'''


class SshStub:
    """Context manager: a fake ssh first on PATH, a temporary remote root, and the calls it received."""

    def __init__(self, alias: str = ALIAS) -> None:
        self.alias = alias
        self.state: Path | None = None
        self.root: Path | None = None
        self._env: Any = None

    def __enter__(self) -> "SshStub":
        self.state = Path(tempfile.mkdtemp(prefix="sshstub-")).resolve()
        self.root = self.state / "root"
        self.root.mkdir()
        bin_dir = self.state / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "ssh"
        fake.write_text(FAKE_SSH.format(python=sys.executable), encoding="utf-8")
        fake.chmod(0o755)
        (self.state / "expect.json").write_text(
            json.dumps({"options": remote.SSH_OPTIONS, "alias": self.alias, "root": str(self.root)}), encoding="utf-8")
        self.set_mode("ok")
        self._env = patch.dict(os.environ, {"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "")})
        self._env.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._env.stop()
        shutil.rmtree(self.state, ignore_errors=True)

    def set_mode(self, mode: str) -> None:
        if mode not in ("ok", "fail", "hang"):
            raise ValueError("sshstub modes: ok, fail, hang")
        (self.state / "mode").write_text(mode, encoding="utf-8")

    def calls(self) -> list[dict[str, Any]]:
        path = self.state / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def path(self, *parts: str) -> str:
        """An absolute "bench host" path below the remote root."""
        return str(self.root.joinpath(*parts))
