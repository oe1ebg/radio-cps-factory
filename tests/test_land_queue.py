"""land_queue arms a factory pull request only when the land policy allows it, refuses with one code per broken rule,
reads again right before it arms, and disarms only what it could have armed. The rules run offline on dicts shaped like
GitHub's REST answers; the command line runs against a gh stub on PATH that answers from files and logs every call.
All logins are invented."""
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


def review(login, state, commit=HEAD, kind="User"):
    return {"user": {"login": login, "type": kind}, "state": state, "commit_id": commit}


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

    def test_only_a_person_s_approval_counts(self):
        self.assertEqual(decide(reviews=[review("helper-bot[bot]", "APPROVED", kind="Bot")],
                                permissions={}), ["no_approval_at_head"])
        self.assertEqual(decide(reviews=[review(APP, "APPROVED", kind="Bot")], permissions={}), ["no_approval_at_head"])
        both = [review("helper-bot[bot]", "APPROVED", kind="Bot"), review("maintainer-one", "APPROVED")]
        self.assertEqual(decide(reviews=both, permissions={"maintainer-one": "write"}), [])
        self.assertEqual(L.approvers_at_head(pr(), both), ["maintainer-one"])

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

    def test_the_real_land_policy_parses_and_protects_the_gate(self):
        land = LAND.read_text(encoding="utf-8")
        self.assertEqual(L.protected_paths(land),
                         [".archon/**", ".github/**", "AGENTS.md", ".archon/factory.json", ".shared/**", ".pack/**",
                          "archon-plugin.json", "tools/ci.sh", "tools/land_queue.py"])
        for gate in ("tools/land_queue.py", ".github/workflows/land-queue.yml"):
            self.assertEqual(decide(files=[{"filename": gate}], land=land), ["protected_path"], gate)

    def test_only_the_steps_own_pull_requests_are_disarmed(self):
        self.assertTrue(L.ours(["no_approval_at_head", "changes_requested", "files_unreadable"]))
        for code in ("app_login_unset", "author_not_app", "protected_path"):
            self.assertFalse(L.ours(["no_approval_at_head", code]), code)


ARMED = {"id": "PR_node", "autoMergeRequest": {"enabledAt": "x"}, "mergeQueueEntry": {"id": "q"}}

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
seen = sum(1 for line in open(home / "calls.log", encoding="utf-8") if json.loads(line)[-1].split("?")[0] == path)
answer = answers.get(path + "#2", answers[path]) if seen > 1 else answers[path]
for page in answer if "--paginate" in args else [answer]:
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

    def run_tool(self):
        (self.home / "answers.json").write_text(json.dumps(self.answers), encoding="utf-8")
        args = ["--repo", "owner/repo", "--pr", "7", "--app-login", APP, "--policy", str(self.home / "land.md")]
        return subprocess.run([sys.executable, str(TOOL), "sync", *args], env=self.env, capture_output=True,
                              text=True, encoding="utf-8")

    def calls(self):
        path = self.home / "calls.log"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def writes(self):
        return [call for call in self.calls() if call[:2] == ["pr", "merge"]
                or (call[:2] == ["api", "graphql"] and any(a.startswith("query=mutation") for a in call))]

    def result(self, done):
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_an_allowed_pull_request_is_armed_at_its_head_with_the_queue_s_method(self):
        self.assertEqual(self.result(self.run_tool()), {"pr": 7, "head": HEAD, "action": "queued", "codes": []})
        self.assertEqual(self.writes(), [["pr", "merge", "7", "--repo", "owner/repo", "--auto",
                                          "--match-head-commit", HEAD]])
        reads = [call for call in self.calls() if call[-1].startswith("repos/owner/repo/pulls/7/reviews")]
        self.assertEqual(len(reads), 2)  # read again right before arming

    def test_a_queued_pull_request_is_left_in_the_queue(self):
        self.answers["state"] = {"id": "PR_node", "autoMergeRequest": None, "mergeQueueEntry": {"id": "q"}}
        self.assertEqual(self.result(self.run_tool())["action"], "armed")
        self.assertEqual(self.writes(), [])

    def test_auto_merge_armed_earlier_is_armed_again_at_the_head(self):
        self.answers["state"] = {"id": "PR_node", "autoMergeRequest": {"enabledAt": "x"}, "mergeQueueEntry": None}
        self.assertEqual(self.result(self.run_tool())["action"], "queued")
        writes = self.writes()
        self.assertIn("disablePullRequestAutoMerge", writes[0][3])
        self.assertEqual(writes[1:], [["pr", "merge", "7", "--repo", "owner/repo", "--auto", "--match-head-commit", HEAD]])

    def test_a_change_request_that_comes_in_while_a_run_checks_stops_the_arming(self):
        # approve, then a change request lands while the approval's run checks: its second read sees it
        self.answers["repos/owner/repo/pulls/7/reviews#2"] = [[review("maintainer-one", "APPROVED"),
                                                               review("maintainer-two", "CHANGES_REQUESTED")]]
        self.assertEqual(self.result(self.run_tool()), {"pr": 7, "head": HEAD, "action": "refused",
                                                        "codes": ["changes_requested"]})
        self.assertEqual(self.writes(), [])

    def test_the_run_of_a_change_request_disarms_what_an_earlier_run_armed(self):
        # approve, change request, and the approval's run arms last: the change request's run comes after it
        # (one group per pull request) and takes the pull request out again
        self.answers["state"] = ARMED
        self.answers["repos/owner/repo/pulls/7/reviews"] = [[review("maintainer-one", "APPROVED"),
                                                             review("maintainer-two", "CHANGES_REQUESTED")]]
        self.assertEqual(self.result(self.run_tool()), {"pr": 7, "head": HEAD, "action": "disarmed",
                                                        "codes": ["changes_requested"]})
        mutations = [next(a for a in call if a.startswith("query=")) for call in self.writes()]
        self.assertEqual(len(mutations), 2)
        self.assertIn("disablePullRequestAutoMerge", mutations[0])
        self.assertIn("dequeuePullRequest", mutations[1])
        self.assertTrue(all(["-f", "id=PR_node"] == call[-2:] for call in self.writes()))

    def test_a_push_disarms_the_step_s_own_pull_request(self):
        self.answers["state"] = ARMED
        self.answers["repos/owner/repo/pulls/7/reviews"] = [[review("maintainer-one", "APPROVED", OLD)]]
        self.assertEqual(self.result(self.run_tool())["action"], "disarmed")

    def test_a_refusal_merges_nothing_and_names_codes_only(self):
        self.answers["repos/owner/repo/pulls/7/files"] = [[{"filename": "docs/a.md"}], [{"filename": ".github/x"}]]
        done = self.run_tool()
        self.assertEqual(self.result(done)["codes"], ["protected_path"])
        self.assertNotIn(".github", done.stdout)
        self.assertEqual(self.writes(), [])

    def test_an_incomplete_file_list_refuses(self):
        self.answers["repos/owner/repo/pulls/7"] = pr(changed_files=3001)
        self.assertEqual(self.result(self.run_tool())["codes"], ["files_unreadable"])
        self.assertEqual(self.writes(), [])

    def test_a_pull_request_the_step_could_not_have_armed_is_never_disarmed(self):
        cases = {
            "protected_path": ("repos/owner/repo/pulls/7/files",
                               [[{"filename": "docs/a.md"}], [{"filename": "AGENTS.md"}]]),
            "author_not_app": ("repos/owner/repo/pulls/7",
                               pr(changed_files=2, user={"login": "someone", "type": "User"})),
        }
        for code, (path, answer) in cases.items():
            with self.subTest(code):
                self.setUp()
                self.answers["state"], self.answers[path] = ARMED, answer
                self.assertEqual(self.result(self.run_tool()), {"pr": 7, "head": HEAD, "action": "refused",
                                                                "codes": [code]})
                self.assertEqual(self.writes(), [])

    def test_a_bot_approval_neither_counts_nor_fails_the_run(self):
        # the stub has no permission answer for the bot: a lookup would fail the run
        self.answers["repos/owner/repo/pulls/7/reviews"] = [[review("helper-bot[bot]", "APPROVED", kind="Bot")]]
        self.assertEqual(self.result(self.run_tool())["codes"], ["no_approval_at_head"])
        self.answers["repos/owner/repo/pulls/7/reviews"] = [[review("helper-bot[bot]", "APPROVED", kind="Bot"),
                                                             review("maintainer-one", "APPROVED")]]
        (self.home / "calls.log").unlink()
        self.assertEqual(self.result(self.run_tool())["action"], "queued")
        self.assertNotIn("helper-bot", json.dumps(self.calls()))

    def test_a_gh_error_exits_non_zero_and_merges_nothing(self):
        (self.home / "fail").write_text("", encoding="utf-8")
        done = self.run_tool()
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(done.stdout, "")
        self.assertIn("HTTP 502", done.stderr)
        self.assertEqual(self.writes(), [])


if __name__ == "__main__":
    unittest.main()
