"""land_queue enqueues a factory pull request only when the land policy allows it, refuses with one code per broken
rule, and a refusal never undoes what a person armed. The rules run offline on dicts shaped like GitHub's REST answers;
the command line runs against a gh stub on PATH that answers from files and logs every call. All logins are invented."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "land_queue.py"
LAND = ROOT / "profiles" / "pack" / "factory" / "policy" / "land.md"
sys.path.insert(0, str(ROOT / "tools"))
import land_queue as L  # noqa: E402

APP = "example-factory[bot]"
HEAD, OLD = "a" * 40, "b" * 40
POLICY = "# Land policy\n\n- It touches no protected path. Protected paths: `.github/**`, `AGENTS.md`, `.shared/**`.\n"


def pr(**changes):
    value = {"number": 7, "state": "open", "draft": False, "changed_files": 1,
             "user": {"login": APP, "type": "Bot"}, "head": {"sha": HEAD},
             "base": {"ref": "main", "repo": {"default_branch": "main"}}}
    value.update(changes)
    return value


def review(login, state, commit=HEAD):
    return {"user": {"login": login}, "state": state, "commit_id": commit}


def decide(pull=None, reviews=None, permissions=None, files=None, land=POLICY, app=APP):
    return L.decide(pull or pr(), [review("maintainer-one", "APPROVED")] if reviews is None else reviews,
                    {"maintainer-one": "write"} if permissions is None else permissions,
                    [{"filename": "docs/setup.md"}] if files is None else files, land, app)


class Rules(unittest.TestCase):
    def test_an_allowed_pull_request_has_no_code(self):
        self.assertEqual(decide(), [])

    def test_the_author_must_be_the_app(self):
        self.assertEqual(decide(pr(user={"login": "someone", "type": "User"})), ["author_not_app"])
        self.assertEqual(decide(pr(user={"login": APP, "type": "User"})), ["author_not_app"])

    def test_an_unset_app_login_refuses(self):
        self.assertEqual(decide(app=""), ["app_login_unset", "author_not_app"])

    def test_the_pull_request_must_be_open_ready_and_on_the_default_branch(self):
        self.assertEqual(decide(pr(draft=True)), ["pr_not_open"])
        self.assertEqual(decide(pr(state="closed")), ["pr_not_open"])
        self.assertEqual(decide(pr(base={"ref": "other", "repo": {"default_branch": "main"}})), ["pr_not_open"])

    def test_an_approval_is_needed_at_the_head(self):
        self.assertEqual(decide(reviews=[]), ["no_approval_at_head"])
        self.assertEqual(decide(reviews=[review("maintainer-one", "APPROVED", OLD)]), ["no_approval_at_head"])
        self.assertEqual(decide(reviews=[review("maintainer-one", "COMMENTED")]), ["no_approval_at_head"])

    def test_the_approver_needs_write_access(self):
        for permission in ("read", "triage", "none"):
            self.assertEqual(decide(permissions={"maintainer-one": permission}), ["approver_without_write"])
        self.assertEqual(decide(permissions={"maintainer-one": "admin"}), [])
        self.assertEqual(decide(reviews=[review("reader", "APPROVED"), review("maintainer-one", "APPROVED")],
                                permissions={"reader": "read", "maintainer-one": "write"}), [])

    def test_a_change_request_refuses_until_its_author_approves(self):
        requested = [review("maintainer-one", "APPROVED"), review("maintainer-two", "CHANGES_REQUESTED")]
        self.assertEqual(decide(reviews=requested), ["changes_requested"])
        turned = [review("maintainer-one", "CHANGES_REQUESTED"), review("maintainer-one", "APPROVED")]
        self.assertEqual(decide(reviews=turned), [])
        commented = [review("maintainer-one", "APPROVED"), review("maintainer-one", "COMMENTED")]
        self.assertEqual(decide(reviews=commented), [])

    def test_a_dismissed_approval_does_not_count(self):
        dismissed = [review("maintainer-one", "APPROVED"), review("maintainer-one", "DISMISSED")]
        self.assertEqual(decide(reviews=dismissed), ["no_approval_at_head"])

    def test_every_protected_path_form_refuses(self):
        for item in ({"filename": ".github/x"}, {"filename": "AGENTS.md"}, {"filename": ".shared/a/b"},
                     {"filename": "docs/moved.md", "previous_filename": ".shared/old.md"}):
            self.assertEqual(decide(files=[{"filename": "docs/a.md"}, item]), ["protected_path"], item)
        for item in ({"filename": ".github"}, {"filename": "docs/AGENTS.md"}, {"filename": ".shared-x/a"}):
            self.assertEqual(decide(files=[item]), [], item)

    def test_an_unreadable_policy_or_file_list_refuses(self):
        self.assertEqual(decide(land=None), ["policy_unreadable"])
        self.assertEqual(decide(land="# Land policy\n"), ["policy_unreadable"])
        self.assertEqual(decide(land="Protected paths: none.\n"), ["policy_unreadable"])
        self.assertEqual(L.decide(pr(), [review("maintainer-one", "APPROVED")], {"maintainer-one": "write"}, None,
                                  POLICY, APP), ["files_unreadable"])

    def test_the_real_land_policy_parses(self):
        self.assertEqual(L.protected_paths(LAND.read_text(encoding="utf-8")),
                         [".archon/**", ".github/**", "AGENTS.md", ".archon/factory.json", ".shared/**", ".pack/**",
                          "archon-plugin.json", "tools/ci.sh"])


STUB = r"""
import json, os, sys
from pathlib import Path
home = Path(os.environ["GH_STUB_HOME"])
args = sys.argv[1:]
with open(home / "calls.log", "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
if (home / "fail").exists():
    sys.stderr.write("HTTP 502: bad gateway\n")
    sys.exit(1)
answers = json.loads((home / "answers.json").read_text(encoding="utf-8"))
if args[:2] == ["pr", "merge"]:
    sys.exit(0)
if args[:2] == ["api", "graphql"]:
    query = next(a for a in args if a.startswith("query="))
    if query.startswith("query=query"):
        print(json.dumps({"data": {"repository": {"pullRequest": answers["state"]}}}))
    else:
        print("{}")
    sys.exit(0)
path = args[-1].split("?")[0]
for page in answers[path] if "--paginate" in args else [answers[path]]:
    print(json.dumps(page))
"""


class CommandLine(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="land-queue-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        (self.home / "stub.py").write_text(STUB, encoding="utf-8")
        (bin_dir / "gh").write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, self.home / "stub.py"))
        (bin_dir / "gh").chmod(0o755)
        (self.home / "land.md").write_text(POLICY, encoding="utf-8")
        self.env = {**os.environ, "GH_STUB_HOME": str(self.home),
                    "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]}
        base = "repos/owner/repo/pulls/7"
        self.answers = {
            base: pr(changed_files=2),
            base + "/reviews": [[review("maintainer-one", "COMMENTED")], [review("maintainer-one", "APPROVED")]],
            base + "/files": [[{"filename": "docs/a.md"}], [{"filename": "docs/b.md"}]],
            "repos/owner/repo/collaborators/maintainer-one/permission": {"permission": "write"},
            "state": {"id": "PR_node", "autoMergeRequest": None, "mergeQueueEntry": None},
        }

    def run_tool(self, command="enqueue"):
        (self.home / "answers.json").write_text(json.dumps(self.answers), encoding="utf-8")
        args = ["--repo", "owner/repo", "--pr", "7"]
        if command == "enqueue":
            args += ["--app-login", APP, "--policy", str(self.home / "land.md")]
        return subprocess.run([sys.executable, str(TOOL), command, *args], env=self.env, capture_output=True,
                              text=True, encoding="utf-8")

    def calls(self):
        path = self.home / "calls.log"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def writes(self):
        return [call for call in self.calls() if call[:2] == ["pr", "merge"]
                or (call[:2] == ["api", "graphql"] and any(a.startswith("query=mutation") for a in call))]

    def test_an_allowed_pull_request_is_armed_at_its_head(self):
        done = self.run_tool()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {"pr": 7, "head": HEAD, "action": "queued", "codes": []})
        self.assertEqual(self.writes(), [["pr", "merge", "7", "--repo", "owner/repo", "--auto", "--merge",
                                          "--match-head-commit", HEAD]])

    def test_a_refusal_merges_nothing_and_names_codes_only(self):
        self.answers["repos/owner/repo/pulls/7/files"] = [[{"filename": "docs/a.md"}], [{"filename": ".github/x"}]]
        done = self.run_tool()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["action"], "refused")
        self.assertEqual(json.loads(done.stdout)["codes"], ["protected_path"])
        self.assertNotIn(".github", done.stdout)
        self.assertEqual(self.writes(), [])

    def test_an_incomplete_file_list_refuses(self):
        self.answers["repos/owner/repo/pulls/7"] = pr(changed_files=3001)
        done = self.run_tool()
        self.assertEqual(json.loads(done.stdout)["codes"], ["files_unreadable"])
        self.assertEqual(self.writes(), [])

    def test_a_refusal_never_disarms_what_a_person_armed(self):
        armed = {"id": "PR_node", "autoMergeRequest": {"enabledAt": "x"}, "mergeQueueEntry": {"id": "q"}}
        cases = {
            "protected_path": ("repos/owner/repo/pulls/7/files",
                               [[{"filename": "docs/a.md"}], [{"filename": "AGENTS.md"}]]),
            "author_not_app": ("repos/owner/repo/pulls/7", pr(changed_files=2, user={"login": "someone", "type": "User"})),
            "no_approval_at_head": ("repos/owner/repo/pulls/7/reviews", [[review("maintainer-one", "APPROVED", OLD)]]),
        }
        for code, (path, answer) in cases.items():
            with self.subTest(code):
                self.setUp()
                self.answers["state"], self.answers[path] = armed, answer
                done = self.run_tool()
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(json.loads(done.stdout)["action"], "refused")
                self.assertEqual(json.loads(done.stdout)["codes"], [code])
                self.assertEqual(self.writes(), [])

    def test_disarm_turns_auto_merge_off_and_leaves_the_queue(self):
        self.answers["state"] = {"id": "PR_node", "autoMergeRequest": {"enabledAt": "x"}, "mergeQueueEntry": {"id": "q"}}
        done = self.run_tool("disarm")
        self.assertEqual(json.loads(done.stdout), {"pr": 7, "action": "disarmed", "codes": []})
        mutations = [next(a for a in call if a.startswith("query=")) for call in self.writes()]
        self.assertEqual(len(mutations), 2)
        self.assertIn("disablePullRequestAutoMerge", mutations[0])
        self.assertIn("dequeuePullRequest", mutations[1])
        self.assertTrue(all(["-f", "id=PR_node"] == call[-2:] for call in self.writes()))

    def test_disarm_does_nothing_when_nothing_is_armed(self):
        done = self.run_tool("disarm")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["action"], "none")
        self.assertEqual(self.writes(), [])

    def test_a_gh_error_exits_non_zero_and_merges_nothing(self):
        (self.home / "fail").write_text("", encoding="utf-8")
        for command in ("enqueue", "disarm"):
            done = self.run_tool(command)
            self.assertNotEqual(done.returncode, 0)
            self.assertEqual(done.stdout, "")
            self.assertIn("HTTP 502", done.stderr)
        self.assertEqual(self.writes(), [])


if __name__ == "__main__":
    unittest.main()
