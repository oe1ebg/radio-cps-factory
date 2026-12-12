"""The merge queue step's workflow: its triggers, its scopes, the default-branch checkout of the helper, the guards that
pick enqueue or disarm (disarm only for the App's pull requests), one concurrency group per job, and nothing that
merges past the branch rules."""
import re
import unittest
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "land-queue.yml"
APPROVED = "      && github.event.review.state == 'approved'\n"


def problems(text: str) -> list[str]:
    """What breaks the step's rules in the text of the workflow."""
    found = []
    head, _, jobs = text.partition("\njobs:\n")
    blocks = dict(re.findall(r"(?ms)^  (\w+):\n(.*?)(?=^  \w+:\n|\Z)", jobs))
    if "  pull_request_review:\n    types: [submitted, dismissed]\n" not in head \
            or "  pull_request:\n    types: [synchronize]\n" not in head:
        found.append("triggers")
    if "\npermissions: {}\n" not in head:
        found.append("top-level permissions")
    code = re.sub(r"(?m)^\s*#.*\n", "", text)
    for word in ("pull_request_target", "--admin", "--squash", "--rebase", "secrets."):
        if word in code:
            found.append("forbidden: " + word)
    if sorted(blocks) != ["disarm", "enqueue"]:
        return found + ["jobs"]
    same_repo = "github.event.pull_request.head.repo.full_name == github.repository"
    for name, block in blocks.items():
        scopes = re.search(r"(?m)^    permissions:\n((?:      .+\n)+)", block)
        if not scopes or scopes.group(1) != "      contents: write\n      pull-requests: write\n":
            found.append(name + ": permissions")
        if "ref: ${{ github.event.repository.default_branch }}\n          persist-credentials: false\n" not in block:
            found.append(name + ": checkout")
        if same_repo not in block:
            found.append(name + ": same repository")
    enqueue = blocks["enqueue"]
    if "github.event.action == 'submitted'" not in enqueue or APPROVED not in enqueue:
        found.append("enqueue: approved review")
    if "tools/land_queue.py enqueue" not in enqueue or "--policy profiles/pack/factory/policy/land.md" not in enqueue \
            or "--app-login \"$APP_LOGIN\"" not in enqueue or "APP_LOGIN: ${{ vars.FACTORY_APP_LOGIN }}" not in enqueue:
        found.append("enqueue: helper")
    disarm = blocks["disarm"]
    if "vars.FACTORY_APP_LOGIN != '' && github.event.pull_request.user.login == vars.FACTORY_APP_LOGIN" not in disarm:
        found.append("disarm: App author")
    for name, block in blocks.items():
        if "      group: land-queue-%s-${{ github.event.pull_request.number }}\n" % name not in block:
            found.append(name + ": concurrency")
    if re.search(r"(?m)^concurrency:", head):
        found.append("shared concurrency")
    for guard in ("github.event_name == 'pull_request'", "github.event.action == 'dismissed'",
                  "github.event.review.state == 'changes_requested'"):
        if guard not in disarm:
            found.append("disarm: " + guard)
    if "tools/land_queue.py disarm" not in disarm:
        found.append("disarm: helper")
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
        def last(old, new):
            before, found, after = self.text.rpartition(old)
            return before + new + after if found else self.text

        cases = {
            "enqueue: approved review": self.text.replace(APPROVED, ""),
            "forbidden: --admin": self.text.replace("enqueue --repo", "enqueue --admin --repo"),
            "forbidden: pull_request_target": self.text.replace("  pull_request:\n", "  pull_request_target:\n"),
            "enqueue: checkout": self.text.replace("persist-credentials: false", "persist-credentials: true", 1),
            "disarm: permissions": last("      pull-requests: write\n",
                                        "      pull-requests: write\n      actions: write\n"),
            "disarm: App author": self.text.replace("&& vars.FACTORY_APP_LOGIN != '' && "
                                                    "github.event.pull_request.user.login == vars.FACTORY_APP_LOGIN\n", ""),
            "disarm: concurrency": self.text.replace("land-queue-disarm-", "land-queue-enqueue-"),
            "disarm: github.event_name == 'pull_request'": self.text.replace("github.event_name == 'pull_request'\n",
                                                                             "false\n"),
        }
        for code, broken in cases.items():
            self.assertNotEqual(broken, self.text, code)
            self.assertIn(code, problems(broken))


if __name__ == "__main__":
    unittest.main()
