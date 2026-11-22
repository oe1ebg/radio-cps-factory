"""Every $node.output.field a prompt or a with: value uses must be declared in that node's output_format.

Archon fails such a node at run time ("references field ... which is not declared"), and `archon validate`
does not catch it, so this test does.
"""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
REF = re.compile(r"\$([a-z][a-z0-9-]*)\.output\.([a-z_][a-z0-9_]*)")


def load(path):
    import json
    import subprocess
    # PyYAML is not a dependency; ask Bun (present wherever Archon runs) to parse YAML.
    out = subprocess.run(["bun", "-e", "const y=require('yaml');console.log(JSON.stringify(y.parse(require('fs').readFileSync(process.argv[1],'utf8'))))", str(path)],
                         capture_output=True, text=True, cwd=ROOT)
    if out.returncode != 0:
        raise unittest.SkipTest("bun with the yaml package is needed: " + out.stderr[:200])
    return json.loads(out.stdout)


def nodes(items):
    for node in items:
        yield node
        yield from nodes((node.get("loop_group") or {}).get("nodes", []))


class PromptReferenceTests(unittest.TestCase):
    def test_references_are_declared(self):
        for workflow in sorted(ROOT.glob("*/*.yaml")):
            doc = load(workflow)
            declared = {n["id"]: set(((n.get("output_format") or {}).get("properties") or {}).keys())
                        for n in nodes(doc["nodes"])}
            texts = [(workflow.name, workflow.read_text())]
            texts += [(p.name, p.read_text()) for p in (workflow.parent / "commands").glob("*.md")]
            for name, text in texts:
                for node, field in REF.findall(text):
                    if node not in declared:
                        continue  # $INPUTS and other workflows' nodes
                    self.assertIn(field, declared[node], name + " uses $" + node + ".output." + field)


if __name__ == "__main__":
    unittest.main()


class SandboxTests(unittest.TestCase):
    """Agents may write the tool caches they build with, never devices, the signing key or the whole home."""
    def test_agent_sandbox(self):
        sandbox = load(ROOT / "rcf-deliver" / "rcf-deliver.yaml")["sandbox"]
        fs = sandbox["filesystem"]
        self.assertTrue(sandbox["enabled"])
        self.assertFalse(sandbox["allowUnsandboxedCommands"])
        for device in ("/dev/cu.*", "/dev/tty.*"):
            self.assertIn(device, fs["denyRead"])
            self.assertIn(device, fs["denyWrite"])
        self.assertIn("~/.archon/factory/signing", fs["denyRead"])
        for cache in ("~/.cache/uv", "~/Library/Caches/pnpm", "~/.cache/pnpm", "~/Library/Caches/ms-playwright", "~/.cache/ms-playwright"):
            self.assertIn(cache, fs["allowWrite"])  # macOS and Linux locations
        for path in fs["allowWrite"]:
            self.assertTrue(path.startswith("~/") and len(path.strip("/")) > 2, path)  # inside home, never home itself
            self.assertNotIn(".archon", path)
            self.assertNotIn("..", path)
