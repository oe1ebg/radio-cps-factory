"""The CI workflow's merge queue stub: in the merge queue, the macOS check reports from Ubuntu and runs no step."""
import re
import unittest
from pathlib import Path

CI = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"


def steps(text: str) -> list[str]:
    """The steps of the checks job, each as its block of lines."""
    body = text.split("\n    steps:\n", 1)[1]
    return [block for block in re.split(r"(?m)^(?=      - )", body) if block.strip()]


class MergeQueueStub(unittest.TestCase):
    def setUp(self):
        self.text = CI.read_text(encoding="utf-8")

    def test_the_stub_runs_on_ubuntu_in_the_merge_queue_only(self):
        self.assertIn("runs-on: ${{ (github.event_name == 'merge_group' && matrix.os == 'macos-15') && 'ubuntu-24.04'"
                      " || matrix.os }}", self.text)
        self.assertIn("STUB: ${{ github.event_name == 'merge_group' && matrix.os == 'macos-15' }}", self.text)

    def test_every_step_but_the_note_is_skipped_in_the_stub(self):
        blocks = steps(self.text)
        self.assertIn("if: env.STUB == 'true'\n", blocks[0])
        self.assertNotIn("run: tools", blocks[0])
        for block in blocks[1:]:
            self.assertRegex(block, r"(?m)^        if: env\.STUB != 'true'( && .+)?$", block.splitlines()[0])

    def test_a_step_without_the_guard_is_found(self):
        broken = self.text.replace("      - name: Checks\n        if: env.STUB != 'true'\n", "      - name: Checks\n")
        self.assertNotEqual(broken, self.text)
        guarded = [bool(re.search(r"(?m)^        if: env\.STUB != 'true'", b)) for b in steps(broken)[1:]]
        self.assertIn(False, guarded)

    def test_the_checks_step_runs_ci_sh(self):
        self.assertIn("run: tools/ci.sh", steps(self.text)[-1])


if __name__ == "__main__":
    unittest.main()
