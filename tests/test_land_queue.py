"""land_queue queues a factory pull request only when the land policy allows it and its checks are green, refuses with
one code per broken rule, reads again right before it queues, and dequeues only what it could have queued. The rules run
offline on dicts shaped like GitHub's REST answers; the gate action runs through rcf.py against a gh stub on PATH that
answers from files and logs every call, with the land policy of a temporary pack. All logins are invented."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / ".shared" / "rcf.py"
LAND = ROOT / "profiles" / "pack" / "factory" / "policy" / "land.md"
sys.path.insert(0, str(ROOT / ".shared"))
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
                          "archon-plugin.json", "tools/ci.sh", "rcf-land-queue/**", "profiles/**"])
        for gate in (".shared/land_queue.py", "rcf-land-queue/rcf-land-queue.yaml", "rcf-land-queue/scripts/sync.ts",
                     ".pack/pack.yaml", "profiles/pack/factory/policy/land.md", "profiles/site/factory/settings.json"):
            self.assertEqual(decide(files=[{"filename": gate}], land=land), ["protected_path"], gate)

    def test_the_land_policy_comes_from_the_frozen_pack_only(self):
        with tempfile.TemporaryDirectory(prefix="land-pack-") as pack:
            folder = Path(pack) / "profiles" / "pack" / "factory" / "policy"
            folder.mkdir(parents=True)
            (folder / "land.md").write_text(POLICY, encoding="utf-8")
            with patch.dict(os.environ, {"PACK_DIR": pack}):
                self.assertEqual(L.land_policy("pack"), POLICY)
                self.assertIsNone(L.land_policy("site"))  # a profile of the pack without the file
                self.assertIsNone(L.land_policy("product"))  # not a Software Factory profile
                self.assertIsNone(L.land_policy("../pack"))
                self.assertEqual(decide(land=L.land_policy("site")), ["policy_unreadable"])

    def test_checks_must_be_green_at_the_head(self):
        def state(rollup, oid=HEAD):
            return {"commits": {"nodes": [{"commit": {"oid": oid, "statusCheckRollup": rollup and {"state": rollup}}}]}}
        self.assertIsNone(L.checks_code(state("SUCCESS"), HEAD))
        for rollup in ("FAILURE", "ERROR"):
            self.assertEqual(L.checks_code(state(rollup), HEAD), "checks_red")
        for rollup in ("PENDING", "EXPECTED", None):
            self.assertEqual(L.checks_code(state(rollup), HEAD), "checks_pending")
        self.assertEqual(L.checks_code(state("SUCCESS", OLD), HEAD), "checks_pending")  # a newer head than checked
        self.assertEqual(L.checks_code({"commits": None}, HEAD), "checks_pending")

    def test_only_the_steps_own_pull_requests_are_dequeued(self):
        self.assertTrue(L.ours(["no_approval_at_head", "changes_requested", "files_unreadable"]))
        for code in ("app_login_unset", "author_not_app", "protected_path"):
            self.assertFalse(L.ours(["no_approval_at_head", code]), code)


QUEUED = {"id": "PR_node", "mergeQueueEntry": {"id": "q"}}


def state(queued=False, rollup="SUCCESS", oid=HEAD):
    return {"id": "PR_node", "mergeQueueEntry": {"id": "q"} if queued else None,
            "commits": {"nodes": [{"commit": {"oid": oid, "statusCheckRollup": rollup and {"state": rollup}}}]}}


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


class Gate(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="land-queue-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        (self.home / "stub.py").write_text(STUB, encoding="utf-8")
        (bin_dir / "gh").write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, self.home / "stub.py"))
        (bin_dir / "gh").chmod(0o755)
        policy = self.home / "pack" / "profiles" / "pack" / "factory" / "policy"
        policy.mkdir(parents=True)
        (policy / "land.md").write_text(POLICY, encoding="utf-8")
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("FACTORY_GH_TOKEN", "GITHUB_APP_ID", "GITHUB_APP_PRIVATE_KEY", "GITHUB_APP_PRIVATE_KEY_PATH")}
        self.env.update({"GH_STUB_HOME": str(self.home), "PACK_DIR": str(self.home / "pack"),
                         "ARCHON_HOME": str(self.home / "archon"),
                         "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]})
        base = "repos/owner/repo/pulls/7"
        self.answers = {
            base: pr(changed_files=2),
            base + "/reviews": [[review("maintainer-one", "COMMENTED")], [review("maintainer-one", "APPROVED")]],
            base + "/files": [[{"filename": "docs/a.md"}], [{"filename": "docs/b.md"}]],
            "repos/owner/repo/collaborators/maintainer-one/permission": {"permission": "write"},
            "state": state(),
        }
        self.data = {"repo": "owner/repo", "pr": 7, "app_login": APP, "profile": "pack"}

    def run_gate(self):
        (self.home / "answers.json").write_text(json.dumps(self.answers), encoding="utf-8")
        return subprocess.run([sys.executable, "-I", str(GATE), "land_queue_sync"], cwd=self.home,
                              env={**self.env, "INPUTS_DATA": json.dumps(self.data)}, capture_output=True, text=True,
                              encoding="utf-8")

    def calls(self):
        path = self.home / "calls.log"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def writes(self):
        return [call for call in self.calls()
                if call[:2] == ["api", "graphql"] and any(a.startswith("query=mutation") for a in call)]

    def mutation(self, call):
        return next(a for a in call if a.startswith("query="))

    def result(self, done):
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = done.stdout.splitlines()
        self.assertEqual(len(lines), 1)
        return json.loads(lines[0])

    def test_an_allowed_pull_request_with_green_checks_is_queued_at_its_head(self):
        self.assertEqual(self.result(self.run_gate()), {"pr": 7, "head": HEAD, "action": "queued", "codes": []})
        writes = self.writes()
        self.assertEqual(len(writes), 1)
        self.assertIn("enqueuePullRequest", self.mutation(writes[0]))
        self.assertIn("expectedHeadOid", self.mutation(writes[0]))
        self.assertEqual(writes[0][-4:], ["-f", "id=PR_node", "-f", "head=" + HEAD])
        reads = [call for call in self.calls() if call[-1].startswith("repos/owner/repo/pulls/7/reviews")]
        self.assertEqual(len(reads), 2)  # read again right before queueing

    def test_a_queued_pull_request_is_left_in_the_queue(self):
        self.answers["state"] = state(queued=True)
        self.assertEqual(self.result(self.run_gate()), {"pr": 7, "head": HEAD, "action": "in_queue", "codes": []})
        self.assertEqual(self.writes(), [])

    def test_pending_or_red_checks_wait_and_change_nothing(self):
        for rollup, code in (("PENDING", "checks_pending"), (None, "checks_pending"), ("FAILURE", "checks_red")):
            with self.subTest(rollup):
                self.setUp()
                self.answers["state"] = state(rollup=rollup)
                self.assertEqual(self.result(self.run_gate()), {"pr": 7, "head": HEAD, "action": "waiting",
                                                                "codes": [code]})
                self.assertEqual(self.writes(), [])

    def test_a_change_request_that_comes_in_while_a_run_checks_stops_the_enqueue(self):
        # approve, then a change request lands while the approval's run checks: its second read sees it
        self.answers["repos/owner/repo/pulls/7/reviews#2"] = [[review("maintainer-one", "APPROVED"),
                                                               review("maintainer-two", "CHANGES_REQUESTED")]]
        self.assertEqual(self.result(self.run_gate()), {"pr": 7, "head": HEAD, "action": "refused",
                                                        "codes": ["changes_requested"]})
        self.assertEqual(self.writes(), [])

    def test_a_change_request_dequeues_what_an_earlier_run_queued(self):
        self.answers["state"] = state(queued=True)
        self.answers["repos/owner/repo/pulls/7/reviews"] = [[review("maintainer-one", "APPROVED"),
                                                             review("maintainer-two", "CHANGES_REQUESTED")]]
        self.assertEqual(self.result(self.run_gate()), {"pr": 7, "head": HEAD, "action": "dequeued",
                                                        "codes": ["changes_requested"]})
        writes = self.writes()
        self.assertEqual(len(writes), 1)
        self.assertIn("dequeuePullRequest", self.mutation(writes[0]))
        self.assertEqual(writes[0][-2:], ["-f", "id=PR_node"])

    def test_a_push_dequeues_the_step_s_own_pull_request(self):
        self.answers["state"] = state(queued=True)
        self.answers["repos/owner/repo/pulls/7/reviews"] = [[review("maintainer-one", "APPROVED", OLD)]]
        self.assertEqual(self.result(self.run_gate())["action"], "dequeued")

    def test_a_refusal_with_nothing_queued_changes_nothing_and_names_codes_only(self):
        self.answers["repos/owner/repo/pulls/7/reviews"] = [[review("maintainer-one", "APPROVED", OLD)]]
        self.assertEqual(self.result(self.run_gate()), {"pr": 7, "head": HEAD, "action": "refused",
                                                        "codes": ["no_approval_at_head"]})
        self.assertEqual(self.writes(), [])
        self.setUp()
        self.answers["repos/owner/repo/pulls/7/files"] = [[{"filename": "docs/a.md"}], [{"filename": ".github/x"}]]
        self.answers["repos/owner/repo/pulls/7/reviews"] = [[review("maintainer-one", "APPROVED", OLD)],
                                                            [review("maintainer-two", "CHANGES_REQUESTED")]]
        done = self.run_gate()
        self.assertEqual(sorted(self.result(done)), ["action", "codes", "head", "pr"])
        self.assertNotIn(".github", done.stdout)
        self.assertNotIn("maintainer", done.stdout)
        self.assertEqual(self.writes(), [])

    def test_an_incomplete_file_list_refuses(self):
        self.answers["repos/owner/repo/pulls/7"] = pr(changed_files=3001)
        self.assertEqual(self.result(self.run_gate())["codes"], ["files_unreadable"])
        self.assertEqual(self.writes(), [])

    def test_an_unknown_profile_refuses_with_policy_unreadable(self):
        self.data["profile"] = "site"  # the temporary pack has no land policy for it
        self.assertEqual(self.result(self.run_gate())["codes"], ["policy_unreadable"])
        self.assertEqual(self.writes(), [])

    def test_a_pull_request_the_step_could_not_have_queued_is_never_dequeued(self):
        cases = {
            "protected_path": ("repos/owner/repo/pulls/7/files",
                               [[{"filename": "docs/a.md"}], [{"filename": "AGENTS.md"}]]),
            "author_not_app": ("repos/owner/repo/pulls/7",
                               pr(changed_files=2, user={"login": "someone", "type": "User"})),
        }
        for code, (path, answer) in cases.items():
            with self.subTest(code):
                self.setUp()
                self.answers["state"], self.answers[path] = state(queued=True), answer
                self.assertEqual(self.result(self.run_gate()), {"pr": 7, "head": HEAD, "action": "refused",
                                                                "codes": [code]})
                self.assertEqual(self.writes(), [])
        self.setUp()
        self.data["app_login"] = ""
        self.answers["state"] = state(queued=True)
        self.assertEqual(self.result(self.run_gate())["codes"], ["app_login_unset", "author_not_app"])
        self.assertEqual(self.writes(), [])

    def test_a_bot_approval_neither_counts_nor_fails_the_run(self):
        # the stub has no permission answer for the bot: a lookup would fail the run
        self.answers["repos/owner/repo/pulls/7/reviews"] = [[review("helper-bot[bot]", "APPROVED", kind="Bot")]]
        self.assertEqual(self.result(self.run_gate())["codes"], ["no_approval_at_head"])
        self.answers["repos/owner/repo/pulls/7/reviews"] = [[review("helper-bot[bot]", "APPROVED", kind="Bot"),
                                                             review("maintainer-one", "APPROVED")]]
        (self.home / "calls.log").unlink()
        self.assertEqual(self.result(self.run_gate())["action"], "queued")
        self.assertNotIn("helper-bot", json.dumps(self.calls()))

    def test_a_gh_error_exits_non_zero_and_changes_nothing(self):
        (self.home / "fail").write_text("", encoding="utf-8")
        done = self.run_gate()
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(done.stdout, "")
        self.assertIn("HTTP 502", done.stderr)
        self.assertEqual(self.writes(), [])

    def test_the_pull_request_url_from_the_land_result_is_read_as_its_number(self):
        self.data["pr"] = "https://github.com/owner/repo/pull/7"
        self.assertEqual(self.result(self.run_gate()), {"pr": 7, "head": HEAD, "action": "queued", "codes": []})

    def test_bad_inputs_fail_without_a_gh_call(self):
        urls = ("https://github.com/other/repo/pull/7", "https://example.com/owner/repo/pull/7",
                "https://github.com/owner/repo/issues/7", "https://github.com/owner/repo/pull/0")
        for data in ({"repo": "owner/repo", "pr": "x"}, {"repo": "owner", "pr": 7}, {"repo": "owner/repo", "pr": True},
                     *({"repo": "owner/repo", "pr": url} for url in urls)):
            with self.subTest(data):
                self.data = data
                self.assertNotEqual(self.run_gate().returncode, 0)
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
