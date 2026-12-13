"""The merge queue step's workflow: its triggers, its scopes, the default-branch checkout of the helper, one job in one
concurrency group per pull request, the policy path as a variable with this repository's default, no merge method, and
nothing that merges past the branch rules."""
import re
import unittest
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "land-queue.yml"
GROUP = ("    concurrency:\n      group: land-queue-${{ github.event.pull_request.number }}\n"
         "      cancel-in-progress: false\n")
POLICY = "POLICY: ${{ vars.FACTORY_LAND_POLICY || 'profiles/pack/factory/policy/land.md' }}\n"


def problems(text: str) -> list[str]:
    """What breaks the step's rules in the text of the workflow."""
    found = []
    head, _, jobs = text.partition("\njobs:\n")
    blocks = dict(re.findall(r"(?ms)^  (\w+):\n(.*?)(?=^  \w+:\n|\Z)", jobs))
    if "  pull_request_review:\n    types: [submitted, dismissed]\n" not in head \
            or "  pull_request:\n    types: [synchronize, ready_for_review, converted_to_draft]\n" not in head:
        found.append("triggers")
    if "\npermissions: {}\n" not in head:
        found.append("top-level permissions")
    if re.search(r"(?m)^concurrency:", head):
        found.append("workflow concurrency")
    code = re.sub(r"(?m)^\s*#.*\n", "", text)
    for word in ("pull_request_target", "--admin", "--merge ", "--squash", "--rebase", "secrets."):
        if word in code:
            found.append("forbidden: " + word.strip())
    if sorted(blocks) != ["sync"]:
        return found + ["jobs"]
    sync = blocks["sync"]
    if not sync.startswith("    if: github.event.pull_request.head.repo.full_name == github.repository\n"):
        found.append("same repository")
    if GROUP not in sync:
        found.append("concurrency")
    scopes = re.search(r"(?m)^    permissions:\n((?:      .+\n)+)", sync)
    if not scopes or scopes.group(1) != "      contents: write\n      pull-requests: write\n":
        found.append("permissions")
    if "ref: ${{ github.event.repository.default_branch }}\n          persist-credentials: false\n" not in sync:
        found.append("checkout")
    if POLICY not in sync or "APP_LOGIN: ${{ vars.FACTORY_APP_LOGIN }}\n" not in sync \
            or 'tools/land_queue.py sync --repo "$REPO" --pr "$PR" --app-login "$APP_LOGIN" --policy "$POLICY"' \
            not in sync:
        found.append("helper")
    return found


class LandQueueWorkflow(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def test_the_workflow_keeps_its_rules(self):
        self.assertEqual(problems(self.text), [])

    def test_the_checkout_is_pinned_like_ci(self):
        ci = (WORKFLOW.parent / "ci.yml").read_text(encoding="utf-8")
        pins = set(re.findall(r"uses: (actions/checkout@\S+ # \S+)", self.text))
        self.assertEqual(pins, set(re.findall(r"uses: (actions/checkout@\S+ # \S+)", ci)))

    def test_a_broken_copy_is_caught(self):
        cases = {
            "forbidden: --admin": self.text.replace("sync --repo", "sync --admin --repo"),
            "forbidden: --merge": self.text.replace("sync --repo", "sync --merge --repo"),
            "forbidden: pull_request_target": self.text.replace("  pull_request:\n", "  pull_request_target:\n"),
            "checkout": self.text.replace("persist-credentials: false", "persist-credentials: true"),
            "permissions": self.text.replace("      pull-requests: write\n",
                                             "      pull-requests: write\n      actions: write\n"),
            "same repository": self.text.replace(
                "    if: github.event.pull_request.head.repo.full_name == github.repository\n", ""),
            "concurrency": self.text.replace("group: land-queue-${{", "group: land-queue-${{ github.run_id }}-${{"),
            "helper": self.text.replace(" || 'profiles/pack/factory/policy/land.md'", ""),
            "triggers": self.text.replace("[synchronize, ready_for_review, converted_to_draft]", "[synchronize]"),
            "jobs": self.text.replace("  sync:\n", "  enqueue:\n"),
        }
        for code, broken in cases.items():
            self.assertNotEqual(broken, self.text, code)
            self.assertIn(code, problems(broken))


if __name__ == "__main__":
    unittest.main()
