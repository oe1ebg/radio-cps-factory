""".shared/bridge.ts: how a script node's inputs reach the gate."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
GATE = "import json, os\nprint(json.dumps({k: len(v) for k, v in json.loads(os.environ['INPUTS_DATA']).items()}))\n"


class BridgeTests(unittest.TestCase):
    def data(self, **env):
        """The length of every input the gate gets, from a stand-in for rcf.py beside the bridge."""
        with tempfile.TemporaryDirectory(prefix="rcf-bridge-test-") as temp:
            folder = Path(temp)
            shutil.copy(ROOT / ".shared" / "bridge.ts", folder)
            (folder / "rcf.py").write_text(GATE)
            (folder / "node.ts").write_text('import { run } from "./bridge.ts";\nawait run("x");\n')
            files = {}
            for key, value in env.pop("files", {}).items():
                (folder / key).write_text(value)
                files[key] = str(folder / key)
            clean = {k: v for k, v in os.environ.items() if not k.startswith(("INPUTS_", "ARCHON_"))}
            done = subprocess.run(["bun", "--no-env-file", "run", str(folder / "node.ts")], capture_output=True, text=True,
                                  env={**clean, **env, **({"ARCHON_ENV_FILES": json.dumps(files)} if files else {})})
            self.assertEqual(done.returncode, 0, done.stderr)
            return json.loads(done.stdout)

    def test_an_input_too_large_for_the_environment_is_read_from_its_file(self):
        """Archon 0.21 sets the variable of a value over 128 KiB empty and lists its file in ARCHON_ENV_FILES."""
        # Over half of Linux's limit is enough: the bridge hands the data on in one variable.
        self.assertEqual(self.data(INPUTS_PLAN="", INPUTS_ISSUE="46x", files={"INPUTS_PLAN": "p" * 100_000, "ARGUMENTS": "m"}),
                         {"plan": 100_000, "issue": 3})

    def test_without_the_file_list_the_environment_is_read(self):
        self.assertEqual(self.data(INPUTS_PLAN="plan"), {"plan": 4})


if __name__ == "__main__":
    unittest.main()
